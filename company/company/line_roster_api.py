# -*- coding: utf-8 -*-
# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

import json
import calendar
from datetime import datetime, date, timedelta
import frappe
from frappe.utils import getdate, now_datetime, cint, flt

# ----------------------------------------------------------------------
# 1. CENTRAL LINE RESOLVER
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_applicable_line(employee, attendance_date):
	"""
	Central resolver to determine an employee's applicable line for a given date.
	Resolution Order:
	  1. Date-specific Employee Line Roster assignment (Active)
	  2. Line Rotation schedule assignment (Active)
	  3. Employee's Default Line (line_order) from Employee record
	"""
	if not employee or not attendance_date:
		return None

	target_date = getdate(attendance_date)
	date_str = target_date.strftime("%Y-%m-%d")

	# 1. Check Date-specific Employee Line Roster
	roster = frappe.db.sql("""
		SELECT name, line_order, line_name, assignment_type, effective_from, effective_to
		FROM `tabEmployee Line Roster`
		WHERE employee = %(employee)s
		  AND status = 'Active'
		  AND effective_from <= %(date_str)s
		  AND (effective_to IS NULL OR effective_to >= %(date_str)s)
		ORDER BY 
			CASE 
				WHEN assignment_type = 'Override' THEN 1 
				WHEN assignment_type IN ('Face Biometric Change', 'Face Recognition') THEN 2
				ELSE 3 
			END ASC,
			CASE WHEN effective_to IS NOT NULL THEN 1 ELSE 2 END ASC,
			DATEDIFF(COALESCE(effective_to, '2099-12-31'), effective_from) ASC,
			modified DESC
		LIMIT 1
	""", {"employee": employee, "date_str": date_str}, as_dict=1)

	if roster and roster[0].line_order:
		r = roster[0]
		line_details = get_line_metadata(r.line_order)
		return {
			"line_order": r.line_order,
			"line_name": r.line_name or (line_details.get("line_name") if line_details else r.line_order),
			"source": "ROSTER",
			"roster_id": r.name,
			"assignment_type": r.assignment_type,
			"details": line_details
		}

	# 2. Check Active Line Rotation
	rotations = frappe.db.sql("""
		SELECT r.name, r.rotation_name, r.frequency, r.start_date, r.end_date,
		       r.exclude_holidays, r.exclude_weekly_offs, r.department
		FROM `tabLine Rotation` r
		INNER JOIN `tabLine Rotation Assignee` a ON a.parent = r.name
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
				FROM `tabLine Rotation`
				WHERE department = %(department)s
				  AND status = 'Active'
				  AND start_date <= %(date_str)s
				  AND end_date >= %(date_str)s
				ORDER BY modified DESC
			""", {"department": emp_dept, "date_str": date_str}, as_dict=1)

	for rot in rotations:
		# Check if today is a weekly-off or holiday and rotation excludes it
		is_weekly_off = target_date.weekday() == 6  # Sunday by default
		if rot.exclude_weekly_offs and is_weekly_off:
			continue

		if rot.exclude_holidays and is_holiday_for_date(target_date):
			continue

		# Calculate sequence index
		sequences = frappe.db.sql("""
			SELECT step_number, line_order, line_name
			FROM `tabLine Rotation Sequence`
			WHERE parent = %(parent)s
			ORDER BY step_number ASC
		""", {"parent": rot.name}, as_dict=1)

		if not sequences:
			continue

		start_dt = getdate(rot.start_date)
		seq_count = len(sequences)
		frequency = (rot.frequency or "Weekly").lower()

		days_diff = (target_date - start_dt).days
		if days_diff < 0:
			continue

		if frequency == "daily":
			step_idx = days_diff % seq_count
		elif frequency == "bi-weekly":
			step_idx = (days_diff // 14) % seq_count
		elif frequency == "monthly":
			months_diff = (target_date.year - start_dt.year) * 12 + (target_date.month - start_dt.month)
			step_idx = months_diff % seq_count
		else:  # weekly
			step_idx = (days_diff // 7) % seq_count

		selected_line = sequences[step_idx].line_order
		line_details = get_line_metadata(selected_line)
		return {
			"line_order": selected_line,
			"line_name": sequences[step_idx].line_name or (line_details.get("line_name") if line_details else selected_line),
			"source": "ROTATION",
			"rotation_name": rot.rotation_name,
			"details": line_details
		}

	# 3. Fallback to Employee's Default Line (line_order), preserving pre-change default for historical dates
	default_line = frappe.db.get_value("Employee", employee, "line_order")
	history_map = get_default_line_change_history_map([employee])
	default_line = resolve_default_line_for_date(default_line, target_date, history_map.get(employee))
	if default_line:
		line_details = get_line_metadata(default_line)
		return {
			"line_order": default_line,
			"line_name": line_details.get("line_name") if line_details else default_line,
			"source": "DEFAULT",
			"details": line_details
		}

	return None


def get_default_line_change_history_map(emp_ids):
	"""Batch-fetches active/superseded DEFAULT_LINE_CHANGE history rows ordered chronologically."""
	if not emp_ids:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT h.employee, h.effective_from, h.previous_line, h.new_line, h.creation
		FROM `tabEmployee Line Roster History` h
		LEFT JOIN `tabEmployee Line Roster` r ON r.name = h.roster_id
		WHERE h.employee IN %(emp_ids)s
		  AND h.source IN ('DEFAULT_LINE_CHANGE', 'LINE_CHANGE', 'Default Line Change', 'DEFAULT LINE CHANGE', 'Line Change')
		  AND h.new_line IS NOT NULL AND h.new_line != ''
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


def resolve_default_line_for_date(current_default_line, target_date, history_rows=None):
	"""
	Resolves the effective default line for target_date.
	If a Default Line Change took effect after target_date, returns the previous_line
	that was active prior to the earliest subsequent line change.
	"""
	if history_rows:
		target_d = getdate(target_date)
		for row in history_rows:
			if row.effective_from and getdate(row.effective_from) > target_d:
				return row.previous_line or None
	return current_default_line


def get_line_metadata(line_order):
	"""Returns cached Line Order master metadata."""
	if not line_order:
		return None
	line = frappe.db.get_value("Line Order", line_order, ["name", "line_name", "status", "description"], as_dict=1)
	return line


def is_holiday_for_date(target_date):
	"""Checks if given date is a non-working holiday in Holiday List."""
	d_str = target_date.strftime("%Y-%m-%d") if isinstance(target_date, (date, datetime)) else str(target_date)
	return frappe.db.exists("Holidays", {"holiday_date": d_str, "is_working_day": 0}) is not None


def record_roster_history(roster_id, employee, employee_name, effective_from, effective_to=None, previous_line=None, new_line=None, changed_by=None, reason=None, source="MANUAL"):
	"""Creates an immutable audit log entry in Employee Line Roster History."""
	try:
		if not employee_name and employee:
			employee_name = frappe.db.get_value("Employee", employee, "employee_name")

		history = frappe.new_doc("Employee Line Roster History")
		history.roster_id = roster_id or ""
		history.employee = employee
		history.employee_name = employee_name or employee
		history.effective_from = effective_from

		canonical_sources = {
			"face_biometric_change": "FACE_BIOMETRIC_CHANGE",
			"face biometric change": "FACE_BIOMETRIC_CHANGE",
			"face_recognition": "FACE_BIOMETRIC_CHANGE",
			"face recognition": "FACE_BIOMETRIC_CHANGE",
			"face_biometric": "FACE_BIOMETRIC_CHANGE",
			"face biometric": "FACE_BIOMETRIC_CHANGE",
			"default_line_change": "DEFAULT_LINE_CHANGE",
			"default line change": "DEFAULT_LINE_CHANGE",
			"line_change": "DEFAULT_LINE_CHANGE",
			"line change": "DEFAULT_LINE_CHANGE",
			"manual": "MANUAL",
			"bulk": "BULK",
			"rotation": "ROTATION",
			"override": "OVERRIDE",
		}
		raw_source = (source or "MANUAL").strip().lower()
		history.source = canonical_sources.get(raw_source, "MANUAL")

		if not effective_to and history.source != "DEFAULT_LINE_CHANGE":
			effective_to = effective_from
		history.effective_to = effective_to or None

		# Validate links to Line Order so invalid strings don't cause LinkValidationError
		if previous_line:
			if not frappe.db.exists("Line Order", previous_line):
				matched = frappe.db.get_value("Line Order", {"line_name": previous_line}, "name")
				previous_line = matched or None
		else:
			previous_line = None
		history.previous_line = previous_line

		if new_line:
			if not frappe.db.exists("Line Order", new_line):
				matched = frappe.db.get_value("Line Order", {"line_name": new_line}, "name")
				new_line = matched or None
		else:
			new_line = None
		history.new_line = new_line

		user = changed_by or frappe.session.user
		if not user or not frappe.db.exists("User", user):
			user = "Administrator"
		history.changed_by = user

		# Prevent duplicate log entry if one with identical properties was already logged
		if roster_id and employee:
			existing = frappe.db.sql("""
				SELECT name FROM `tabEmployee Line Roster History`
				WHERE roster_id = %(roster_id)s
				  AND employee = %(employee)s
				  AND COALESCE(previous_line, '') = COALESCE(%(previous_line)s, '')
				  AND COALESCE(new_line, '') = COALESCE(%(new_line)s, '')
				  AND source = %(source)s
				LIMIT 1
			""", {
				"roster_id": roster_id,
				"employee": employee,
				"previous_line": previous_line or '',
				"new_line": new_line or '',
				"source": history.source
			})
			if existing:
				return

		history.changed_at = now_datetime()
		history.reason = reason or "Roster assignment changed"
		history.insert(ignore_permissions=True)
		frappe.db.commit()
	except Exception as e:
		frappe.log_error(f"Failed to record line roster history: {str(e)}", "Line Roster History")


# ----------------------------------------------------------------------
# 2. CONFLICT CHECKING & CRUD APIS
# ----------------------------------------------------------------------

@frappe.whitelist()
def check_roster_conflict(employee, effective_from, effective_to=None, exclude_name=None):
	"""Returns any active overlapping line roster assignments for the employee."""
	if not employee or not effective_from:
		return []

	eff_from = effective_from
	eff_to = effective_to or effective_from

	query = """
		SELECT name, line_order, line_name, effective_from, effective_to, assignment_type
		FROM `tabEmployee Line Roster`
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
	"""Creates a new Employee Line Roster assignment."""
	if isinstance(data, str):
		data = json.loads(data)

	employee = data.get("employee")
	line_order = data.get("line_order") or data.get("line")
	effective_from = data.get("effective_from")
	effective_to = data.get("effective_to")
	if not effective_to and data.get("assignment_type") != "Line Change":
		effective_to = effective_from
	assignment_type = data.get("assignment_type", "Manual")
	reason = data.get("reason", "")
	status = data.get("status", "Active")

	if not employee or not line_order or not effective_from:
		frappe.throw("Employee, Line Order, and Effective From are required.")

	# If assignment type is Override or Line Change, cancel conflicting active records only if fully superseded
	if assignment_type in ("Override", "Line Change"):
		conflicts = check_roster_conflict(employee, effective_from, effective_to)
		for c in conflicts:
			c_from = str(c.effective_from)
			c_to = str(c.effective_to) if c.effective_to else None
			req_from = str(effective_from)
			req_to = str(effective_to) if effective_to else None

			# Only cancel if c has no dates outside the new assignment (exact match or subset)
			is_exact_or_subset = (c_from >= req_from and req_to is not None and c_to is not None and c_to <= req_to)
			is_line_change_replace = (assignment_type == "Line Change" and not effective_to and not c.effective_to)

			if is_exact_or_subset or is_line_change_replace:
				# Check if c was a Face Biometric Change record
				c_is_face = (
					c.assignment_type in ("Face Biometric Change", "Face Recognition", "FACE_BIOMETRIC_CHANGE")
					or (c.get("reason") and any(k in str(c.get("reason")).lower() for k in ("face recognition", "face biometric")))
					or bool(frappe.db.get_value("Employee Line Roster History", {"roster_id": c.name, "source": "FACE_BIOMETRIC_CHANGE"}, "name"))
				)

				# Preserve the source/assignment_type as Face Biometric Change if it was originally Face Biometric
				c_source_type = "Face Biometric Change" if c_is_face else c.assignment_type
				c_history_source = "FACE_BIOMETRIC_CHANGE" if c_is_face else ("OVERRIDE" if assignment_type == "Override" else "DEFAULT_LINE_CHANGE")

				orig_c_reason = c.get("reason") or ""
				if c_is_face and not any(k in orig_c_reason.lower() for k in ("face recognition", "face biometric")):
					c_cancel_reason = f"Face Recognition Line Change: Overridden by {assignment_type} for {line_order} ({effective_from} to {effective_to or 'ongoing'})"
				elif orig_c_reason:
					c_cancel_reason = f"{orig_c_reason} | Overridden by {assignment_type} for {line_order} ({effective_from} to {effective_to or 'ongoing'})"
				else:
					c_cancel_reason = f"Overridden by {assignment_type} for {line_order} ({effective_from} to {effective_to or 'ongoing'})"

				frappe.db.set_value("Employee Line Roster", c.name, {
					"status": "Cancelled",
					"assignment_type": c_source_type,
					"reason": c_cancel_reason
				})
				record_roster_history(
					roster_id=c.name,
					employee=employee,
					employee_name=None,
					effective_from=c.effective_from,
					effective_to=c.effective_to,
					previous_line=c.line_order,
					new_line=None,
					changed_by=frappe.session.user,
					reason=f"Overridden by {assignment_type}",
					source=c_history_source
				)

	doc = frappe.new_doc("Employee Line Roster")
	doc.employee = employee
	doc.line_order = line_order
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
	"""Updates an existing Employee Line Roster assignment."""
	if isinstance(data, str):
		data = json.loads(data)

	if not frappe.db.exists("Employee Line Roster", name):
		frappe.throw(f"Employee Line Roster record {name} not found.")

	doc = frappe.get_doc("Employee Line Roster", name)

	if "employee" in data:
		doc.employee = data["employee"]
	if "line_order" in data or "line" in data:
		doc.line_order = data.get("line_order") or data.get("line")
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
	"""Cancels or permanently deletes a line roster assignment."""
	if not frappe.db.exists("Employee Line Roster", name):
		frappe.throw(f"Employee Line Roster {name} not found.")

	is_delete = cint(delete_permanently) == 1 or str(delete_permanently).lower() in ("true", "1")
	doc = frappe.get_doc("Employee Line Roster", name)

	if is_delete:
		frappe.db.sql("DELETE FROM `tabEmployee Line Roster History` WHERE roster_id = %s", doc.name)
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
def preview_bulk_assign_lines(employees, line_order, effective_from, effective_to, exclude_weekly_offs=True, exclude_holidays=True):
	"""
	Simulates a bulk line assignment and returns preview details and conflict warnings.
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
	new_line_meta = get_line_metadata(line_order) or {}
	new_line_label = new_line_meta.get("line_name") or line_order

	for emp_id in employees:
		emp = frappe.db.get_value("Employee", emp_id, ["name", "employee_name", "department", "designation", "line_order"], as_dict=1)
		if not emp:
			continue

		applicable = get_applicable_line(emp.name, effective_from)
		current_line_id = (applicable.get("line_order") if applicable else None) or emp.line_order
		current_line_label = (applicable.get("line_name") if applicable else None) or (
			(get_line_metadata(current_line_id) or {}).get("line_name") if current_line_id else None
		) or current_line_id

		is_same_line = bool(current_line_id and current_line_id == line_order)
		if is_same_line:
			conflicts = []
			has_conflict = False
		else:
			conflicts = check_roster_conflict(emp_id, effective_from, effective_to)
			has_conflict = len(conflicts) > 0 or bool(current_line_id and current_line_id != line_order)
			if has_conflict and not conflicts:
				conflicts = [{"name": "DEFAULT", "line_order": current_line_id}]

		if has_conflict:
			conflict_count += 1

		preview_items.append({
			"employee": emp.name,
			"employee_name": emp.employee_name,
			"department": emp.department,
			"designation": emp.designation,
			"current_default_line": emp.line_order,
			"current_line": current_line_label or "",
			"new_line": line_order,
			"new_line_name": new_line_label,
			"effective_from": effective_from,
			"effective_to": effective_to,
			"assigned_days_count": len(dates_to_assign),
			"is_same_line": is_same_line,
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
def bulk_assign_lines(employees, line_order, effective_from, effective_to, assignment_type="Bulk", reason="", exclude_weekly_offs=True, exclude_holidays=True, override_conflicts=False):
	"""
	Performs atomic bulk assignment of lines to multiple employees.
	"""
	if isinstance(employees, str):
		employees = json.loads(employees)

	exclude_weekly_offs = cint(exclude_weekly_offs)
	exclude_holidays = cint(exclude_holidays)
	override_conflicts = cint(override_conflicts)

	start_dt = getdate(effective_from)
	end_dt = getdate(effective_to) if effective_to else start_dt

	if not employees or not line_order or not effective_from:
		frappe.throw("Employees list, Line Order, and Effective From date are required.")

	created_count = 0
	skipped_count = 0
	errors = []

	for emp_id in employees:
		try:
			applicable = get_applicable_line(emp_id, effective_from)
			emp_default_line = frappe.db.get_value("Employee", emp_id, "line_order")
			current_line_id = (applicable.get("line_order") if applicable else None) or emp_default_line

			if current_line_id and current_line_id == line_order:
				skipped_count += 1
				continue

			conflicts = check_roster_conflict(emp_id, effective_from, effective_to)
			has_different_line = bool(current_line_id and current_line_id != line_order)
			if conflicts or has_different_line:
				if override_conflicts:
					for c in conflicts:
						c_is_face = (
							c.assignment_type in ("Face Biometric Change", "Face Recognition", "FACE_BIOMETRIC_CHANGE")
							or (c.get("reason") and any(k in str(c.get("reason")).lower() for k in ("face recognition", "face biometric")))
							or bool(frappe.db.get_value("Employee Line Roster History", {"roster_id": c.name, "source": "FACE_BIOMETRIC_CHANGE"}, "name"))
						)
						c_source_type = "Face Biometric Change" if c_is_face else c.assignment_type
						c_history_source = "FACE_BIOMETRIC_CHANGE" if c_is_face else "OVERRIDE"
						orig_c_reason = c.get("reason") or ""
						if c_is_face and not any(k in orig_c_reason.lower() for k in ("face recognition", "face biometric")):
							c_cancel_reason = f"Face Recognition Line Change: Overridden by bulk assignment for {line_order} ({effective_from} to {effective_to})"
						elif orig_c_reason:
							c_cancel_reason = f"{orig_c_reason} | Overridden by bulk assignment for {line_order} ({effective_from} to {effective_to})"
						else:
							c_cancel_reason = f"Overridden by bulk assignment for {line_order} ({effective_from} to {effective_to})"

						frappe.db.set_value("Employee Line Roster", c.name, {
							"status": "Cancelled",
							"assignment_type": c_source_type,
							"reason": c_cancel_reason
						})
						record_roster_history(
							roster_id=c.name,
							employee=emp_id,
							employee_name=None,
							effective_from=c.effective_from,
							effective_to=c.effective_to,
							previous_line=c.line_order,
							new_line=None,
							changed_by=frappe.session.user,
							reason="Overridden by bulk assignment",
							source=c_history_source
						)
				else:
					skipped_count += 1
					errors.append(f"Employee {emp_id} skipped due to conflict.")
					continue

			doc = frappe.new_doc("Employee Line Roster")
			doc.employee = emp_id
			doc.line_order = line_order
			doc.effective_from = effective_from
			doc.effective_to = effective_to
			doc.assignment_type = assignment_type or "Bulk"
			doc.reason = reason or "Bulk line assignment"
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
def get_monthly_roster(month=None, year=None, department=None, employee=None, search=None, start=0, limit=50):
	"""
	Returns workforce line roster matrix: all employees as rows, month days as columns.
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

	num_days = calendar.monthrange(y, m)[1]
	start_date = date(y, m, 1)
	end_date = date(y, m, num_days)

	start_str = start_date.strftime("%Y-%m-%d")
	end_str = end_date.strftime("%Y-%m-%d")

	# 1. Pre-fetch Holidays for the month once
	# 1. Pre-fetch Holiday Lists & Holidays for the month
	from company.company.shift_roster_api import (
		get_holiday_context_for_range,
		is_date_weekly_off_for_emp,
	)
	assigned_months, holiday_map, hl_week_off_dates = get_holiday_context_for_range(start_date, end_date)

	# 2. Generate Days list for the month
	days_list = []
	for day_idx in range(1, num_days + 1):
		d = date(y, m, day_idx)
		d_str = d.strftime("%Y-%m-%d")
		is_wo = ((d.year, d.month) in assigned_months) and (d in hl_week_off_dates)
		is_h = d in holiday_map
		h_name = holiday_map.get(d, "")

		days_list.append({
			"date": d_str,
			"day": day_idx,
			"day_name": d.strftime("%a"),
			"is_weekend": is_wo,
			"is_holiday": is_h,
			"holiday_name": h_name
		})

	# 3. Build Employee Filters
	emp_filters = {"status": "Active"}
	if department and department != "all":
		emp_filters["department"] = department
	if employee and employee != "all":
		if isinstance(employee, list):
			emp_filters["name"] = ["in", employee]
		elif isinstance(employee, str) and (employee.startswith("[") or "," in employee):
			try:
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
		fields=["name", "employee_name", "department", "designation", "line_order", "weekly_off"],
		order_by="employee_name asc",
		start=start,
		page_length=limit
	)

	# 4. Pre-fetch all active Line Order records for lookup
	all_lines = frappe.db.get_all(
		"Line Order",
		filters={"status": "Active"},
		fields=["name", "line_name", "description"]
	)
	line_lookup = {l.name: l for l in all_lines}

	# 5. Fetch all active line roster assignments for THIS page of employees
	emp_ids = [e.name for e in employees_data]
	emp_rosters = {}
	default_line_history_map = get_default_line_change_history_map(emp_ids) if emp_ids else {}
	if emp_ids:
		roster_records = frappe.db.sql(
			"""
			SELECT 
				name, employee, line_order, line_name, effective_from, effective_to, assignment_type, modified
			FROM `tabEmployee Line Roster`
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

	# 6. Pre-fetch active Line Rotations (if any)
	rotations_emp = {}
	rotations_dept = {}
	rotation_seqs = {}
	active_rotations = frappe.db.sql(
		"""
		SELECT r.name, r.rotation_name, r.frequency, r.start_date, r.end_date,
		       r.exclude_holidays, r.exclude_weekly_offs, r.department,
		       a.employee
		FROM `tabLine Rotation` r
		LEFT JOIN `tabLine Rotation Assignee` a ON a.parent = r.name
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
			SELECT parent, step_number, line_order, line_name
			FROM `tabLine Rotation Sequence`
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
		is_wo = target_d.weekday() == 6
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
				return {
					"line_order": matched.line_order,
					"line_name": matched.line_name or matched.line_order,
					"source": "ROTATION",
					"roster_id": rot.name
				}
		return None

	# 7. Build Employee Matrix
	matrix = []
	for emp in employees_data:
		e_id = emp.name
		r_list = emp_rosters.get(e_id, [])

		emp_lines = {}
		for day_info in days_list:
			d_str = day_info["date"]
			d_obj = getdate(d_str)

			assigned_roster = None
			for r in r_list:
				r_from = getdate(r.effective_from)
				r_to = getdate(r.effective_to) if r.effective_to else None
				if r_from <= d_obj and (r_to is None or d_obj <= r_to):
					if assigned_roster is None:
						assigned_roster = r
					else:
						# Priority:
						# 1. Override beats non-override
						# 2. Date-bounded beats open-ended
						# 3. Shorter duration beats longer duration
						# 4. Newer modified beats older
						r_ov = 1 if r.get("assignment_type") in ("Override", "Face Biometric Change", "Face Recognition") else 0
						curr_ov = 1 if assigned_roster.get("assignment_type") in ("Override", "Face Biometric Change", "Face Recognition") else 0
						if r_ov != curr_ov:
							if r_ov > curr_ov:
								assigned_roster = r
							continue

						r_bd = 1 if r.get("effective_to") else 0
						curr_bd = 1 if assigned_roster.get("effective_to") else 0
						if r_bd != curr_bd:
							if r_bd > curr_bd:
								assigned_roster = r
							continue

						if r_bd and curr_bd:
							r_dur = (getdate(r.effective_to) - getdate(r.effective_from)).days
							curr_dur = (getdate(assigned_roster.effective_to) - getdate(assigned_roster.effective_from)).days
							if r_dur != curr_dur:
								if r_dur < curr_dur:
									assigned_roster = r
								continue

						if str(r.get("modified") or "") >= str(assigned_roster.get("modified") or ""):
							assigned_roster = r

			is_emp_wo = is_date_weekly_off_for_emp(emp, d_obj, assigned_months, hl_week_off_dates)

			if assigned_roster:
				l_name = assigned_roster.line_order
				l_meta = line_lookup.get(l_name, {})
				emp_lines[d_str] = {
					"line_order": l_name,
					"line_name": assigned_roster.line_name or l_meta.get("line_name", l_name),
					"source": "ROSTER",
					"roster_id": assigned_roster.name,
					"assignment_type": assigned_roster.assignment_type,
					"is_weekly_off": is_emp_wo,
					"is_holiday": day_info["is_holiday"]
				}
			else:
				# Resolve rotation or default line in-memory (0 database queries!)
				rot_match = resolve_rotation_in_memory(e_id, emp.department, d_obj, d_str)
				if rot_match:
					l_name = rot_match["line_order"]
					l_meta = line_lookup.get(l_name, {})
					emp_lines[d_str] = {
						"line_order": l_name,
						"line_name": rot_match.get("line_name") or l_meta.get("line_name", l_name),
						"source": "ROTATION",
						"roster_id": rot_match.get("roster_id"),
						"is_weekly_off": is_emp_wo,
						"is_holiday": day_info["is_holiday"]
					}
				else:
					resolved_default_line = resolve_default_line_for_date(
						emp.line_order, d_obj, default_line_history_map.get(e_id)
					)
					if resolved_default_line:
						l_name = resolved_default_line
						l_meta = line_lookup.get(l_name, {})
						emp_lines[d_str] = {
							"line_order": l_name,
							"line_name": l_meta.get("line_name", l_name),
							"source": "DEFAULT",
							"roster_id": None,
							"is_weekly_off": is_emp_wo,
							"is_holiday": day_info["is_holiday"]
						}
					else:
						emp_lines[d_str] = {
							"line_order": None,
							"line_name": "Unassigned",
							"source": "NONE",
							"is_weekly_off": is_emp_wo,
							"is_holiday": day_info["is_holiday"]
						}

		matrix.append({
			"employee": emp.name,
			"employee_name": emp.employee_name,
			"department": emp.department or "-",
			"designation": emp.designation or "-",
			"default_line": emp.line_order or "-",
			"lines": emp_lines
		})

	return {
		"month": m,
		"year": y,
		"month_name": calendar.month_name[m],
		"days": days_list,
		"employees": matrix,
		"total_count": total_count,
		"has_more": (start + len(matrix)) < total_count,
		"lines": all_lines
	}


@frappe.whitelist()
def get_calendar_roster(start_date, end_date, employee=None, department=None):
	"""
	Returns calendar events for Line schedule FullCalendar view.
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
		fields=["name", "employee_name", "line_order", "weekly_off", "date_of_joining"],
	)
	start_dt = getdate(start_date)
	end_dt = getdate(end_date)

	from company.company.shift_roster_api import (
		get_holiday_context_for_range,
		is_date_weekly_off_for_emp,
	)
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
			line_info = get_applicable_line(emp.name, d_str)
			if line_info and line_info.get("line_order"):
				events.append({
					"id": f"{emp.name}_{d_str}",
					"title": f"{emp.employee_name} - {line_info['line_name']}",
					"employee": emp.name,
					"employee_name": emp.employee_name,
					"line_order": line_info["line_order"],
					"line_name": line_info["line_name"],
					"source": line_info.get("source"),
					"start": d_str,
					"end": d_str,
					"allDay": True,
					"roster_id": line_info.get("roster_id")
				})
		curr += timedelta(days=1)

	return events


# ----------------------------------------------------------------------
# 5. LINE ROTATION GENERATION & AUDIT HISTORY
# ----------------------------------------------------------------------

@frappe.whitelist()
def generate_rotation_assignments(rotation_name=None, employees=None, start_date=None, end_date=None, exclude_weekly_offs=1, exclude_holidays=1, override_conflicts=0, data=None):
	"""
	Generates concrete Employee Line Roster entries from a Line Rotation template,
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
		frappe.throw("Line Rotation is required.")

	if not frappe.db.exists("Line Rotation", rotation_name):
		frappe.throw(f"Line Rotation '{rotation_name}' not found.")

	rot = frappe.get_doc("Line Rotation", rotation_name)
	if not rot.sequences:
		frappe.throw("Line Rotation has no line sequences configured.")

	target_employees = employees or []
	if not target_employees and getattr(rot, "assignees", None):
		target_employees = [a.employee for a in rot.assignees if a.employee]
	if not target_employees and getattr(rot, "department", None):
		target_employees = frappe.db.get_all("Employee", filters={"department": rot.department, "status": "Active"}, pluck="name")

	if not target_employees:
		frappe.throw("Please select at least one employee to generate rosters for.")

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

		selected_line = rot.sequences[step_idx].line_order

		for emp_id in target_employees:
			conflicts = check_roster_conflict(emp_id, d_str, d_str)
			if conflicts:
				if override:
					for c in conflicts:
						c_is_face = (
							c.assignment_type in ("Face Biometric Change", "Face Recognition", "FACE_BIOMETRIC_CHANGE")
							or (c.get("reason") and any(k in str(c.get("reason")).lower() for k in ("face recognition", "face biometric")))
							or bool(frappe.db.get_value("Employee Line Roster History", {"roster_id": c.name, "source": "FACE_BIOMETRIC_CHANGE"}, "name"))
						)
						c_source_type = "Face Biometric Change" if c_is_face else c.assignment_type
						c_history_source = "FACE_BIOMETRIC_CHANGE" if c_is_face else "ROTATION"
						orig_c_reason = c.get("reason") or ""
						if c_is_face and not any(k in orig_c_reason.lower() for k in ("face recognition", "face biometric")):
							c_cancel_reason = f"Face Recognition Line Change: Overridden by Rotation '{rot.rotation_name}' generation for {selected_line}"
						elif orig_c_reason:
							c_cancel_reason = f"{orig_c_reason} | Overridden by Rotation '{rot.rotation_name}' generation for {selected_line}"
						else:
							c_cancel_reason = f"Overridden by Rotation '{rot.rotation_name}' generation for {selected_line}"

						frappe.db.set_value("Employee Line Roster", c.name, {
							"status": "Cancelled",
							"assignment_type": c_source_type,
							"reason": c_cancel_reason
						})
						record_roster_history(
							roster_id=c.name,
							employee=emp_id,
							employee_name=None,
							effective_from=c.effective_from,
							effective_to=c.effective_to,
							previous_line=c.line_order,
							new_line=selected_line,
							changed_by=frappe.session.user,
							reason=f"Overridden by Rotation: {rot.rotation_name}",
							source=c_history_source
						)
						overridden += 1
					doc = frappe.new_doc("Employee Line Roster")
					doc.employee = emp_id
					doc.line_order = selected_line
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
				doc = frappe.new_doc("Employee Line Roster")
				doc.employee = emp_id
				doc.line_order = selected_line
				doc.effective_from = d_str
				doc.effective_to = d_str
				doc.assignment_type = "Rotation"
				doc.reason = f"Generated from Rotation: {rot.rotation_name}"
				doc.status = "Active"
				doc.insert(ignore_permissions=True)
				created += 1

		curr += timedelta(days=1)

	frappe.db.commit()
	msg = f"Generated {created} line roster entries for {len(target_employees)} employees."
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
	"""Returns audit history records for line roster assignments."""
	# 1. Clean up any exact duplicate history rows and normalize legacy sources in DB if they exist
	try:
		frappe.db.sql("""
			UPDATE `tabEmployee Line Roster History`
			SET source = 'DEFAULT_LINE_CHANGE'
			WHERE source IN ('DEFAULT LINE CHANGE', 'Default Line Change', 'Line Change', 'LINE_CHANGE')
		""")
		frappe.db.sql("""
			UPDATE `tabEmployee Line Roster History`
			SET source = 'FACE_BIOMETRIC_CHANGE'
			WHERE source IN ('FACE_RECOGNITION', 'Face Recognition', 'FACE BIOMETRIC CHANGE', 'Face Biometric Change', 'face_recognition')
		""")
		# Ensure any cancelled face biometric roster maintains assignment_type and source
		frappe.db.sql("""
			UPDATE `tabEmployee Line Roster`
			SET assignment_type = 'Face Biometric Change'
			WHERE assignment_type = 'Override'
			  AND (
				reason LIKE '%Face Recognition%'
				OR reason LIKE '%Face Biometric%'
				OR name IN (
					SELECT DISTINCT roster_id 
					FROM `tabEmployee Line Roster History` 
					WHERE source = 'FACE_BIOMETRIC_CHANGE'
				)
			  )
		""")
		frappe.db.sql("""
			UPDATE `tabEmployee Line Roster History` h
			INNER JOIN `tabEmployee Line Roster` r ON h.roster_id = r.name
			SET h.source = 'FACE_BIOMETRIC_CHANGE'
			WHERE r.assignment_type = 'Face Biometric Change'
			  AND h.source = 'OVERRIDE'
			  AND h.reason LIKE 'Overridden by%'
		""")
		duplicate_ids = frappe.db.sql("""
			SELECT h1.name
			FROM `tabEmployee Line Roster History` h1
			INNER JOIN `tabEmployee Line Roster History` h2
			  ON h1.roster_id = h2.roster_id
			 AND h1.employee = h2.employee
			 AND COALESCE(h1.previous_line, '') = COALESCE(h2.previous_line, '')
			 AND COALESCE(h1.new_line, '') = COALESCE(h2.new_line, '')
			 AND h1.source = h2.source
			 AND h1.name > h2.name
		""", as_dict=True)
		# Restore any base line rosters that were erroneously cancelled by Face Recognition Line Change
		frappe.db.sql("""
			UPDATE `tabEmployee Line Roster`
			SET status = 'Active',
			    reason = 'Restored active line assignment'
			WHERE status = 'Cancelled'
			  AND reason LIKE 'Replaced by Face Recognition Line Change%'
		""")
		frappe.db.sql("""
			DELETE FROM `tabEmployee Line Roster History`
			WHERE reason LIKE 'Overridden by Face Recognition Line Change%'
		""")
		# Purge any orphaned history records whose roster_id was deleted
		frappe.db.sql("""
			DELETE FROM `tabEmployee Line Roster History`
			WHERE roster_id != ''
			  AND roster_id NOT IN (SELECT name FROM `tabEmployee Line Roster`)
		""")
		if duplicate_ids:
			frappe.db.commit()
	except Exception:
		pass

	# 2. Query history records
	if roster_id:
		records = frappe.db.sql("""
			SELECT name, roster_id, employee, employee_name, effective_from, effective_to,
			       previous_line, new_line, source, changed_by, changed_at, reason, creation
			FROM `tabEmployee Line Roster History`
			WHERE roster_id = %(roster_id)s
			ORDER BY changed_at desc, creation desc
			LIMIT 100
		""", {"roster_id": roster_id}, as_dict=True)
	elif employee:
		records = frappe.db.sql("""
			SELECT h.name, h.roster_id, h.employee, h.employee_name, h.effective_from, h.effective_to,
			       h.previous_line, h.new_line, h.source, h.changed_by, h.changed_at, h.reason, h.creation
			FROM `tabEmployee Line Roster History` h
			INNER JOIN `tabEmployee Line Roster` r ON h.roster_id = r.name
			WHERE h.employee = %(employee)s
			ORDER BY h.changed_at desc, h.creation desc
			LIMIT 100
		""", {"employee": employee}, as_dict=True)
	else:
		records = frappe.db.sql("""
			SELECT h.name, h.roster_id, h.employee, h.employee_name, h.effective_from, h.effective_to,
			       h.previous_line, h.new_line, h.source, h.changed_by, h.changed_at, h.reason, h.creation
			FROM `tabEmployee Line Roster History` h
			INNER JOIN `tabEmployee Line Roster` r ON h.roster_id = r.name
			ORDER BY h.changed_at desc, h.creation desc
			LIMIT 100
		""", as_dict=True)

	# 3. Deduplicate returned list and normalize sources
	canonical_sources = {
		"face_biometric_change": "FACE_BIOMETRIC_CHANGE",
		"face biometric change": "FACE_BIOMETRIC_CHANGE",
		"face_recognition": "FACE_BIOMETRIC_CHANGE",
		"face recognition": "FACE_BIOMETRIC_CHANGE",
		"face_biometric": "FACE_BIOMETRIC_CHANGE",
		"face biometric": "FACE_BIOMETRIC_CHANGE",
		"default_line_change": "DEFAULT_LINE_CHANGE",
		"default line change": "DEFAULT_LINE_CHANGE",
		"line_change": "DEFAULT_LINE_CHANGE",
		"line change": "DEFAULT_LINE_CHANGE",
		"manual": "MANUAL",
		"bulk": "BULK",
		"rotation": "ROTATION",
		"override": "OVERRIDE",
	}
	deduped = []
	seen = set()
	for row in records:
		raw_source = (row.get("source") or "MANUAL").strip().lower()
		row["source"] = canonical_sources.get(raw_source, "MANUAL")
		key = (
			row.get("roster_id") or "",
			row.get("employee") or "",
			row.get("previous_line") or "",
			row.get("new_line") or "",
			row.get("source") or "",
			row.get("reason") or "",
			str(row.get("effective_from") or "")
		)
		if key in seen:
			continue
		seen.add(key)
		deduped.append(row)

	return deduped


# ----------------------------------------------------------------------
# 6. LINE ROTATION CRUD APIS
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_line_rotation_doc(name):
	"""Returns complete Line Rotation doc with sequences and assignees."""
	if not frappe.db.exists("Line Rotation", name):
		frappe.throw(f"Line Rotation '{name}' not found.")
	doc = frappe.get_doc("Line Rotation", name)
	return doc.as_dict()


@frappe.whitelist()
def create_line_rotation_doc(doc):
	"""Creates a new Line Rotation with sequences and assignees child tables."""
	if isinstance(doc, str):
		doc = json.loads(doc)

	rot_name = (doc.get("rotation_name") or "").strip()
	if not rot_name:
		frappe.throw("Rotation Name is required.")

	if frappe.db.exists("Line Rotation", rot_name):
		frappe.throw(f"Line Rotation '{rot_name}' already exists.")

	rotation = frappe.new_doc("Line Rotation")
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
			"line_order": s.get("line_order") or s.get("line"),
			"line_name": s.get("line_name") or s.get("line_order") or s.get("line"),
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
def update_line_rotation_doc(name, doc):
	"""Updates existing Line Rotation and replaces child tables cleanly."""
	if isinstance(doc, str):
		doc = json.loads(doc)

	if not frappe.db.exists("Line Rotation", name):
		frappe.throw(f"Line Rotation '{name}' not found.")

	target_name = name
	new_rot_name = (doc.get("rotation_name") or "").strip()

	# Handle rename if name changed
	if new_rot_name and new_rot_name != name:
		if frappe.db.exists("Line Rotation", new_rot_name):
			frappe.throw(f"Line Rotation '{new_rot_name}' already exists.")
		frappe.rename_doc("Line Rotation", name, new_rot_name, ignore_permissions=True)
		target_name = new_rot_name

	rotation = frappe.get_doc("Line Rotation", target_name)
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
			"line_order": s.get("line_order") or s.get("line"),
			"line_name": s.get("line_name") or s.get("line_order") or s.get("line"),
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
def delete_line_rotation_doc(name):
	"""Deletes Line Rotation doc."""
	if not frappe.db.exists("Line Rotation", name):
		frappe.throw(f"Line Rotation '{name}' not found.")
	frappe.delete_doc("Line Rotation", name, ignore_permissions=True)
	frappe.db.commit()
	return {"success": True}


# ----------------------------------------------------------------------
# 7. HIGH-VOLUME EMPLOYEE SELECTOR
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_filtered_employees(department=None, shift=None, line_order=None, search=None, page=1, page_size=25, status="Active"):
	"""
	Optimized paginated employee query supporting multi-dimensional filters
	for Department, Shift, and Line Order in enterprise HRMS.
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
def get_line_report(from_date=None, to_date=None, employee=None, line=None, status=None, department=None, designation=None, employee_type=None):
	"""
	Returns the Line Report columns and dataset.
	"""
	from company.company.report.line_report.line_report import execute
	if isinstance(employee, str) and (employee.startswith("[") or employee.startswith("{")):
		try:
			employee = json.loads(employee)
		except Exception:
			pass
	filters = {
		"from_date": from_date,
		"to_date": to_date,
		"employee": employee,
		"line": line,
		"status": status,
		"department": department,
		"designation": designation,
		"employee_type": employee_type,
	}
	columns, data = execute(filters)
	return {
		"columns": columns,
		"result": data
	}


# ----------------------------------------------------------------------
# 6. FACE RECOGNITION LINE CHANGE APIS
# ----------------------------------------------------------------------

@frappe.whitelist()
def get_face_catalog(include_all=False, attendance_date=None):
	"""
	Returns active employees with face biometric details and their current line today (or on attendance_date).
	"""
	target_date = getdate(attendance_date) if attendance_date else getdate()
	date_str = target_date.strftime("%Y-%m-%d")

	employees = frappe.db.sql("""
		SELECT 
			e.name, e.employee_id, e.employee_name, e.department, e.designation,
			e.line_order as default_line, e.profile_picture,
			COALESCE(e.face_enrolled, 0) as face_enrolled,
			e.face_enrolled_at, e.face_enrolled_image,
			e.face_descriptor, e.face_3d_landmarks
		FROM `tabEmployee` e
		WHERE e.status = 'Active'
		ORDER BY e.employee_name ASC
	""", as_dict=True)

	# Batch-fetch active date-specific line assignments for the target date (avoids 1,000 N+1 queries)
	# Prioritize: 1. Override, 2. Bounded dates, 3. Shorter duration, 4. Newer modified
	rosters = frappe.db.sql("""
		SELECT r.employee, r.line_order, r.line_name, r.assignment_type
		FROM `tabEmployee Line Roster` r
		WHERE r.status = 'Active'
		  AND r.effective_from <= %(date_str)s
		  AND (r.effective_to IS NULL OR r.effective_to >= %(date_str)s)
		ORDER BY 
			CASE 
				WHEN r.assignment_type = 'Override' THEN 1 
				WHEN r.assignment_type IN ('Face Biometric Change', 'Face Recognition') THEN 2
				ELSE 3 
			END ASC,
			CASE WHEN r.effective_to IS NOT NULL THEN 1 ELSE 2 END ASC,
			DATEDIFF(COALESCE(r.effective_to, '2099-12-31'), r.effective_from) ASC,
			r.modified DESC
	""", {"date_str": date_str}, as_dict=True)
	roster_map = {}
	for r in rosters:
		if r.employee not in roster_map:
			roster_map[r.employee] = {
				"line_order": r.line_order,
				"line_name": r.line_name,
				"source": "LINE_ROSTER"
			}

	catalog = []
	for emp in employees:
		# Resolve current active line for target date via O(1) batch lookup
		current_line_info = roster_map.get(emp.name)
		emp["current_line"] = current_line_info["line_order"] if current_line_info else emp.default_line
		emp["current_line_name"] = current_line_info["line_name"] if current_line_info else emp.default_line
		emp["source"] = current_line_info["source"] if current_line_info else "DEFAULT"

		# Parse descriptor if string
		if emp.face_descriptor and isinstance(emp.face_descriptor, str):
			try:
				emp["face_descriptor"] = json.loads(emp.face_descriptor)
			except Exception:
				pass

		# Parse 3D landmarks if string
		if emp.face_3d_landmarks and isinstance(emp.face_3d_landmarks, str):
			try:
				emp["face_3d_landmarks"] = json.loads(emp.face_3d_landmarks)
			except Exception:
				pass

		catalog.append(emp)

	return catalog


@frappe.whitelist()
def get_live_line_occupancy(attendance_date=None):
	"""
	Returns all active lines with their live headcount for the date.
	Deduplicates active workers by priority so no employee is counted twice.
	"""
	target_date = getdate(attendance_date) if attendance_date else getdate()
	date_str = target_date.strftime("%Y-%m-%d")

	lines = frappe.db.sql("""
		SELECT name, line_name, status, description
		FROM `tabLine Order`
		WHERE status = 'Active'
		ORDER BY line_name ASC
	""", as_dict=True)

	# Fetch all active rosters for this date, deduplicated per employee using priority
	rosters = frappe.db.sql("""
		SELECT r.employee, r.line_order
		FROM `tabEmployee Line Roster` r
		WHERE r.status = 'Active'
		  AND r.effective_from <= %(date_str)s
		  AND (r.effective_to IS NULL OR r.effective_to >= %(date_str)s)
		ORDER BY 
			CASE 
				WHEN r.assignment_type = 'Override' THEN 1 
				WHEN r.assignment_type IN ('Face Biometric Change', 'Face Recognition') THEN 2
				ELSE 3 
			END ASC,
			CASE WHEN r.effective_to IS NOT NULL THEN 1 ELSE 2 END ASC,
			DATEDIFF(COALESCE(r.effective_to, '2099-12-31'), r.effective_from) ASC,
			r.modified DESC
	""", {"date_str": date_str}, as_dict=True)

	assigned_emps = set()
	roster_map = {}
	for r in rosters:
		if r.employee not in assigned_emps:
			assigned_emps.add(r.employee)
			roster_map[r.line_order] = roster_map.get(r.line_order, 0) + 1

	result = []
	for l in lines:
		assigned_count = roster_map.get(l.name, 0)

		# Count default line workers if no overriding roster exists
		if assigned_emps:
			default_count = frappe.db.sql("""
				SELECT count(name)
				FROM `tabEmployee`
				WHERE status = 'Active'
				  AND line_order = %(line)s
				  AND name NOT IN %(assigned_emps)s
			""", {"line": l.name, "assigned_emps": tuple(assigned_emps)})[0][0] or 0
		else:
			default_count = frappe.db.sql("""
				SELECT count(name)
				FROM `tabEmployee`
				WHERE status = 'Active'
				  AND line_order = %(line)s
			""", {"line": l.name})[0][0] or 0

		total_headcount = assigned_count + default_count

		result.append({
			"name": l.name,
			"line_name": l.line_name,
			"description": l.description,
			"assigned_count": total_headcount,
			"capacity": 20,
		})

	return result


def resolve_employee_id(emp_identifier):
	"""
	Resolves an employee identifier (e.g. '0990' or 'EMP00990') to the canonical Employee doc name (e.g. 'EMP00990').
	Ensures employee lookup checks the EMP00xxx format.
	"""
	if not emp_identifier:
		return None
	emp_str = str(emp_identifier).strip()
	if frappe.db.exists("Employee", emp_str):
		return emp_str

	# Check formatted with EMP prefix and 5 digits padding, e.g. 0990 -> EMP00990
	digits = "".join(filter(str.isdigit, emp_str))
	if digits:
		formatted = f"EMP{digits.zfill(5)}"
		if frappe.db.exists("Employee", formatted):
			return formatted

	# Check by employee_id field in Employee table
	name_by_id = frappe.db.get_value("Employee", {"employee_id": emp_str}, "name")
	if name_by_id:
		return name_by_id

	return emp_str


@frappe.whitelist()
def face_recognition_line_change(employee, target_line, effective_from=None, effective_to=None, source_line=None, reason=None, mode="Pre-Fixed"):
	"""
	Performs a line change triggered by Face Recognition.
	Non-destructively overrides the line for the specified date(s) without
	cancelling the employee's default line or ongoing line assignments.
	"""
	if not employee or not target_line:
		frappe.throw("Employee and Target Line are required.")

	employee = resolve_employee_id(employee)

	target_date = getdate(effective_from) if effective_from else getdate()
	effective_from_str = target_date.strftime("%Y-%m-%d")
	effective_to_str = getdate(effective_to).strftime("%Y-%m-%d") if effective_to else effective_from_str

	emp_doc = frappe.get_doc("Employee", employee)

	# Accurately resolve previous line: use source_line if provided, or current applicable line for date, falling back to emp_doc.line_order
	if not source_line:
		applicable = get_applicable_line(employee, effective_from_str)
		prev_line = (applicable.get("line_order") if applicable else None) or emp_doc.line_order
	else:
		prev_line = source_line

	# Only cancel/replace an existing assignment if it was ALREADY a Face Recognition change
	# for the exact same date range (e.g. employee re-scanning today).
	# Base line assignments (Default Line Change, ongoing assignments, multi-day rosters) are NEVER cancelled!
	conflicts = check_roster_conflict(employee, effective_from_str, effective_to_str)
	for c in conflicts:
		c_from = str(c.effective_from)
		c_to = str(c.effective_to) if c.effective_to else None
		is_exact_face_match = (
			c_from == effective_from_str
			and c_to == effective_to_str
			and (c.assignment_type in ("Face Biometric Change", "Face Recognition", "Override") or (c.get("reason") and "face" in str(c.get("reason")).lower()))
		)
		if is_exact_face_match:
			frappe.db.set_value("Employee Line Roster", c.name, {
				"status": "Cancelled",
				"assignment_type": "Face Biometric Change",
				"reason": f"Replaced by new Face Recognition Line Change to {target_line}"
			})
			record_roster_history(
				roster_id=c.name,
				employee=employee,
				employee_name=emp_doc.employee_name,
				effective_from=c.effective_from,
				effective_to=c.effective_to,
				previous_line=c.line_order,
				new_line=target_line,
				changed_by=frappe.session.user,
				reason=f"Overridden by Face Recognition Line Change ({mode})",
				source="FACE_BIOMETRIC_CHANGE"
			)

	# Create new Employee Line Roster with assignment_type="Face Biometric Change"
	roster = frappe.new_doc("Employee Line Roster")
	roster.employee = employee
	roster.employee_name = emp_doc.employee_name
	roster.department = emp_doc.department
	roster.designation = emp_doc.designation
	roster.line_order = target_line
	roster.effective_from = effective_from_str
	roster.effective_to = effective_to_str
	roster.assignment_type = "Face Biometric Change"
	roster.status = "Active"
	roster.reason = reason or f"Face Recognition Line Change ({mode}): {prev_line or 'Unassigned'} ➔ {target_line}"
	roster.insert(ignore_permissions=True)

	frappe.db.commit()

	return {
		"success": True,
		"roster_name": roster.name,
		"employee": employee,
		"employee_name": emp_doc.employee_name,
		"previous_line": prev_line,
		"target_line": target_line,
		"effective_from": effective_from_str,
		"effective_to": effective_to_str,
		"message": f"{emp_doc.employee_name} successfully transferred to {target_line}"
	}


@frappe.whitelist()
def undo_face_line_change(roster_id, employee=None, previous_line=None, effective_from=None):
	"""
	Reverts a line change performed via Face Recognition.
	"""
	if not roster_id:
		frappe.throw("Roster ID is required to undo.")

	if not frappe.db.exists("Employee Line Roster", roster_id):
		frappe.throw(f"Roster record {roster_id} not found.")

	roster = frappe.get_doc("Employee Line Roster", roster_id)
	target_line = roster.line_order
	raw_emp = employee or roster.employee
	emp = resolve_employee_id(raw_emp) or roster.employee
	emp_name = roster.employee_name or (frappe.db.get_value("Employee", emp, "employee_name") if emp else None)
	eff_from = effective_from or roster.effective_from
	eff_to = roster.effective_to

	# Cancel the face change roster
	roster.status = "Cancelled"
	roster.reason = "Undone from Face Recognition Kiosk"
	roster.save(ignore_permissions=True)

	# Check if an active base roster already exists covering eff_from
	has_active = frappe.db.sql("""
		SELECT name, line_order FROM `tabEmployee Line Roster`
		WHERE employee = %(emp)s
		  AND status = 'Active'
		  AND name != %(roster_id)s
		  AND effective_from <= %(eff_from)s
		  AND (effective_to IS NULL OR effective_to >= %(eff_from)s)
		ORDER BY 
			CASE 
				WHEN assignment_type = 'Override' THEN 1 
				WHEN assignment_type IN ('Face Biometric Change', 'Face Recognition') THEN 2
				ELSE 3 
			END ASC,
			CASE WHEN effective_to IS NOT NULL THEN 1 ELSE 2 END ASC,
			DATEDIFF(COALESCE(effective_to, '2099-12-31'), effective_from) ASC,
			modified DESC
		LIMIT 1
	""", {"emp": emp, "roster_id": roster_id, "eff_from": eff_from}, as_dict=True)

	restored_roster_name = None
	# Only create a restored roster if NO active roster exists and previous_line is specified
	if not has_active and previous_line and previous_line != target_line:
		restored = frappe.new_doc("Employee Line Roster")
		restored.employee = emp
		restored.line_order = previous_line
		restored.effective_from = eff_from
		restored.effective_to = eff_to
		restored.assignment_type = "Face Biometric Change"
		restored.status = "Active"
		restored.reason = f"Restored previous line {previous_line} via Undo"
		restored.insert(ignore_permissions=True)
		restored_roster_name = restored.name

	record_roster_history(
		roster_id=roster.name,
		employee=emp,
		employee_name=emp_name,
		effective_from=eff_from,
		effective_to=eff_to,
		previous_line=target_line,
		new_line=has_active[0].line_order if has_active else previous_line,
		changed_by=frappe.session.user,
		reason="Reversed/Undone via Face Recognition Kiosk",
		source="FACE_BIOMETRIC_CHANGE"
	)

	frappe.db.commit()

	return {
		"success": True,
		"message": f"Line change for {emp_name} undone successfully.",
		"restored_roster": restored_roster_name or (has_active[0].name if has_active else None),
		"restored_roster_name": restored_roster_name
	}


@frappe.whitelist()
def save_employee_face_embedding(employee, face_descriptor=None, face_3d_landmarks=None, face_image=None):
	"""
	Saves the 3D Face Descriptor vector, landmarks, and captured image for an Employee.
	"""
	if not employee:
		frappe.throw("Employee is required.")

	employee = resolve_employee_id(employee)

	if not frappe.db.exists("Employee", employee):
		frappe.throw(f"Employee {employee} not found.")

	update_values = {
		"face_enrolled": 1,
		"face_enrolled_at": now_datetime()
	}

	if face_descriptor is not None:
		desc_str = json.dumps(face_descriptor) if not isinstance(face_descriptor, str) else face_descriptor
		update_values["face_descriptor"] = desc_str

	if face_3d_landmarks is not None:
		landmarks_str = json.dumps(face_3d_landmarks) if not isinstance(face_3d_landmarks, str) else face_3d_landmarks
		update_values["face_3d_landmarks"] = landmarks_str

	if face_image and isinstance(face_image, str) and face_image.startswith("data:image"):
		import base64
		from frappe.utils.file_manager import save_file
		if "," not in face_image:
			frappe.throw("Invalid image data. Only JPG and PNG images are allowed.")
		header, encoded = face_image.split(",", 1)
		mime = header.split(";")[0].replace("data:", "").strip().lower()
		allowed_mimes = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png"}
		if mime not in allowed_mimes:
			frappe.throw("Only JPG and PNG images are allowed.")
		ext = allowed_mimes[mime]
		file_data = base64.b64decode(encoded)
		fname = f"face_{employee}_{frappe.utils.now_datetime().strftime('%Y%m%d%H%M%S')}{ext}"
		saved_file = save_file(fname, file_data, "Employee", employee, is_private=0)
		update_values["face_enrolled_image"] = saved_file.file_url

	frappe.db.set_value("Employee", employee, update_values, update_modified=False)
	frappe.db.commit()

	latest_modified = frappe.db.get_value("Employee", employee, "modified")

	return {
		"success": True,
		"message": f"Face enrolled successfully for {employee}",
		"face_enrolled_image": update_values.get("face_enrolled_image"),
		"face_enrolled_at": str(update_values.get("face_enrolled_at")),
		"modified": str(latest_modified) if latest_modified else None
	}


@frappe.whitelist()
def clear_employee_face_embedding(employee):
	"""
	Clears face biometrics for an Employee.
	"""
	if not employee:
		frappe.throw("Employee is required.")

	employee = resolve_employee_id(employee)

	if not frappe.db.exists("Employee", employee):
		frappe.throw(f"Employee {employee} not found.")

	frappe.db.set_value("Employee", employee, {
		"face_enrolled": 0,
		"face_enrolled_at": None,
		"face_enrolled_image": None,
		"face_descriptor": None,
		"face_3d_landmarks": None
	}, update_modified=False)
	frappe.db.commit()

	latest_modified = frappe.db.get_value("Employee", employee, "modified")

	return {
		"success": True,
		"message": f"Face biometrics cleared successfully for {employee}.",
		"modified": str(latest_modified) if latest_modified else None
	}
