# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import getdate

class EmployeeShiftRoster(Document):
	def validate(self):
		self.validate_dates()
		self.validate_shift_status()
		self.fetch_employee_and_shift_details()
		self.validate_conflicts()

	def validate_shift_status(self):
		if self.shift and (self.is_new() or self.has_value_changed("shift")):
			shift_status = frappe.db.get_value("Shift", self.shift, "status")
			if shift_status == "Inactive":
				frappe.throw(f"Shift '{self.shift}' is Inactive and cannot be assigned.")

	def validate_dates(self):
		if not self.effective_from:
			frappe.throw("Effective From date is required")
		if self.effective_to and getdate(self.effective_to) < getdate(self.effective_from):
			frappe.throw("Effective To date cannot be earlier than Effective From date")

	def fetch_employee_and_shift_details(self):
		if self.employee:
			emp = frappe.db.get_value("Employee", self.employee, ["employee_name", "department", "designation"], as_dict=1)
			if emp:
				self.employee_name = emp.employee_name
				self.department = emp.department
				self.designation = emp.designation

		if self.shift:
			shift_name = frappe.db.get_value("Shift", self.shift, "shift_name")
			if shift_name:
				self.shift_name = shift_name

	def validate_conflicts(self):
		if self.status != "Active":
			return

		eff_from = self.effective_from
		eff_to = self.effective_to or self.effective_from

		# Find overlapping active assignments
		overlap_query = """
			SELECT name, shift, effective_from, effective_to
			FROM `tabEmployee Shift Roster`
			WHERE employee = %(employee)s
			  AND status = 'Active'
			  AND name != %(current_name)s
			  AND (
				(effective_to IS NOT NULL AND effective_from <= %(eff_to)s AND effective_to >= %(eff_from)s)
				OR
				(effective_to IS NULL AND effective_from <= %(eff_to)s)
			  )
		"""
		conflicts = frappe.db.sql(overlap_query, {
			"employee": self.employee,
			"current_name": self.name or "",
			"eff_from": eff_from,
			"eff_to": eff_to
		}, as_dict=1)

		if conflicts and self.assignment_type not in ("Override", "Shift Change"):
			conflict_list = ", ".join([f"{c.name} (Shift: {c.shift}, {c.effective_from} to {c.effective_to or c.effective_from})" for c in conflicts])
			frappe.throw(
				f"Shift conflict detected for Employee {self.employee_name or self.employee}. Overlaps with: {conflict_list}. Use Override or Shift Change assignment type if you want to replace existing assignments."
			)

	def after_insert(self):
		from company.company.shift_roster_api import record_roster_history

		default_shift = frappe.db.get_value("Employee", self.employee, "shift")
		source_type = "DEFAULT_SHIFT_CHANGE" if self.assignment_type == "Shift Change" else (self.assignment_type or "MANUAL")
		record_roster_history(
			roster_id=self.name,
			employee=self.employee,
			employee_name=self.employee_name,
			effective_from=self.effective_from,
			effective_to=self.effective_to or self.effective_from,
			previous_shift=default_shift,
			new_shift=self.shift if self.status == "Active" else None,
			changed_by=frappe.session.user,
			reason=self.reason or ("Shift changed from default" if self.assignment_type == "Shift Change" else "Shift roster assignment created"),
			source=source_type
		)

	def on_update(self):
		doc_before_save = self.get_doc_before_save()
		if not doc_before_save:
			return

		from company.company.shift_roster_api import record_roster_history

		status_changed = self.status != doc_before_save.status
		shift_changed = self.shift != doc_before_save.shift

		if status_changed or shift_changed:
			source_type = "DEFAULT_SHIFT_CHANGE" if self.assignment_type == "Shift Change" else (self.assignment_type or "MANUAL")
			if self.status == "Cancelled":
				cancel_reason = self.reason if (self.reason and self.reason not in ("Assignment cancelled", "Roster assignment updated")) else "Cancelled by user"
				record_roster_history(
					roster_id=self.name,
					employee=self.employee,
					employee_name=self.employee_name,
					effective_from=self.effective_from,
					effective_to=self.effective_to or self.effective_from,
					previous_shift=doc_before_save.shift or self.shift,
					new_shift=None,
					changed_by=frappe.session.user,
					reason=cancel_reason,
					source=source_type
				)
			else:
				update_reason = self.reason if (self.reason and self.reason not in ("Roster assignment updated", "Assignment cancelled", "Cancelled by user")) else "Roster assignment updated"
				record_roster_history(
					roster_id=self.name,
					employee=self.employee,
					employee_name=self.employee_name,
					effective_from=self.effective_from,
					effective_to=self.effective_to or self.effective_from,
					previous_shift=doc_before_save.shift,
					new_shift=self.shift,
					changed_by=frappe.session.user,
					reason=update_reason,
					source=source_type
				)
