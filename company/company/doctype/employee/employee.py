import json
import os
import frappe
from frappe.model.document import Document
from frappe.utils import getdate, flt

class Employee(Document):
	def autoname(self):
		target_id = (self.employee_id or self.name or "").strip()
		if target_id and not target_id.lower().startswith("new-employee") and not target_id.lower().startswith("new-"):
			if frappe.db.exists("Employee", target_id):
				frappe.throw(frappe._(f"Employee ID '{target_id}' already exists. Please choose a unique Employee ID."))
			self.name = target_id
			self.employee_id = target_id
		else:
			self.name = frappe.model.naming.make_autoname("BEPL.#####", self.doctype)
			self.employee_id = self.name

	def validate(self):
		# Synchronize name and employee_id
		if self.name and not self.employee_id:
			self.employee_id = self.name
		elif self.employee_id and not self.name:
			self.name = self.employee_id

		# Check duplicate employee_id in tabEmployee (excluding current document)
		if self.employee_id:
			existing = frappe.db.sql(
				"""
				SELECT name FROM `tabEmployee`
				WHERE (name = %s OR employee_id = %s) AND name != %s
				""",
				(self.employee_id, self.employee_id, self.name or ""),
				as_dict=True
			)
			if existing:
				frappe.throw(frappe._(f"Employee ID '{self.employee_id}' already exists for another employee ({existing[0].name})."))

		from company.company.shift_roster_api import is_security_employee
		if not is_security_employee(self):
			self.weekly_off = "Sunday"
		from company.company.utils.employee_validation import validate_and_normalize_employee_fields
		validate_and_normalize_employee_fields(self)
		self.validate_duplicate_components()
		self.validate_status_and_dol()
		self.validate_documents()
		self.validate_image_fields()
		self.validate_bus_route_point()
		self.validate_unique_user()
		self.calculate_totals()

	def validate_image_fields(self):
		import base64
		from frappe.utils.file_manager import save_file

		allowed_mimes = {
			"image/jpeg": ".jpg",
			"image/jpg": ".jpg",
			"image/png": ".png",
		}
		allowed_exts = (".jpg", ".jpeg", ".png")

		for fieldname in ("profile_picture", "face_enrolled_image"):
			val = getattr(self, fieldname, None)
			if not val or not isinstance(val, str):
				continue
			val = val.strip()
			if not val:
				continue

			if val.startswith("data:image/"):
				if "," not in val:
					frappe.throw(frappe._("Invalid image data. Only JPG and PNG images are allowed."))
				header, encoded = val.split(",", 1)
				mime = header.split(";")[0].replace("data:", "").strip().lower()
				if mime not in allowed_mimes:
					frappe.throw(frappe._("Only JPG and PNG images are allowed."))
				ext = allowed_mimes[mime]
				file_data = base64.b64decode(encoded)
				prefix = "face" if fieldname == "face_enrolled_image" else "profile"
				target_name = self.name or self.employee_id or "employee"
				fname = f"{prefix}_{target_name}_{frappe.utils.now_datetime().strftime('%Y%m%d%H%M%S')}{ext}"
				saved_file = save_file(fname, file_data, "Employee", target_name, is_private=0)
				setattr(self, fieldname, saved_file.file_url)
			else:
				clean_path = val.split("?", 1)[0].split("#", 1)[0].lower()
				if not clean_path.endswith(allowed_exts):
					frappe.throw(frappe._("Only JPG and PNG images (.jpg, .jpeg, .png) are allowed."))

	def validate_bus_route_point(self):
		if self.bus_travel_route and not self.bus_route_point:
			frappe.throw(frappe._("Bus Route Point is required when Bus - Travel Route is selected."))
		elif not self.bus_travel_route:
			self.bus_route_point = None

	def validate_unique_user(self):
		if self.user:
			existing_user = frappe.db.get_value(
				"Employee",
				{"user": self.user, "name": ["!=", self.name]},
				["name", "employee_name"],
				as_dict=True
			)
			if existing_user:
				frappe.throw(
					frappe._(f"User Login '{self.user}' is already assigned to Employee {existing_user.employee_name or existing_user.name} ({existing_user.name}).")
				)

	def calculate_totals(self):
		from frappe.utils import flt
		self.total_earnings = round(sum(flt(e.amount) for e in self.get("earnings", [])), 2)
		self.total_deductions = round(sum(flt(d.amount) for d in self.get("deductions", [])), 2)
		self.net_salary = round(self.total_earnings - self.total_deductions, 2)

	def validate_documents(self):
		forbidden_exts = {
			".mp3", ".wav", ".aac", ".m4a", ".ogg", ".wma", ".flac",
			".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm",
			".gif",".exe"
		}
		for doc in self.get("documents", []):
			if doc.attachment:
				clean_url = str(doc.attachment).split("?")[0].split("#")[0]
				ext = os.path.splitext(clean_url)[1].lower()
				if ext in forbidden_exts:
					frappe.throw(
						frappe._(f"File '{doc.attachment}' is not permitted. Audio, video, and GIF files are not allowed in Employee Documents.")
					)

	def validate_status_and_dol(self):
		if self.status == "Active":
			self.date_of_leaving = None
		elif self.status in ("Inactive", "Left"):
			if not self.date_of_leaving:
				frappe.throw(frappe._(f"Date of Leaving (DOL) is required when Status is {self.status}."))
			if self.date_of_leaving and self.date_of_joining:
				if getdate(self.date_of_leaving) < getdate(self.date_of_joining):
					frappe.throw(frappe._("Date of Leaving cannot be before Date of Joining."))

	def validate_duplicate_components(self):
		components = []
		for table in ["earnings", "deductions"]:
			for row in self.get(table):
				if row.component_name in components:
					frappe.throw(f"Duplicate component name: {row.component_name}")
				components.append(row.component_name)

	def on_update(self):
		if self.user:
			frappe.db.set_value("User", self.user, "user_image", self.profile_picture)
		
		self.sync_line_roster_on_update()
		self.manage_user_permissions()
		self.log_history_changes()

	def sync_line_roster_on_update(self):
		if not self.line_order:
			active_line_rosters = frappe.get_all(
				"Employee Line Roster",
				filters={"employee": self.name, "status": "Active"},
				fields=["name"]
			)
			for roster in active_line_rosters:
				frappe.db.set_value("Employee Line Roster", roster.name, "status", "Cancelled")

	def log_history_changes(self):
		old_doc = self.get_doc_before_save()
		user = frappe.session.user or "Administrator"
		user_name = frappe.db.get_value("User", user, "full_name") or user

		if not old_doc:
			# If this is newly created and has skill or skill_level, create initial log entry
			if self.skill or self.skill_level:
				frappe.get_doc({
					"doctype": "Employee Skill History",
					"employee": self.name,
					"employee_name": self.employee_name,
					"from_skill": None,
					"from_skill_level": None,
					"to_skill": self.skill,
					"to_skill_level": self.skill_level,
					"changed_by": user,
					"changed_by_name": user_name,
					"changed_at": frappe.utils.now_datetime(),
					"reason": getattr(self.flags, "skill_change_reason", None) or "Initial Skill Assignment"
				}).insert(ignore_permissions=True)
			if flt(self.ctc) > 0:
				frappe.get_doc({
					"doctype": "Employee Salary History",
					"employee": self.name,
					"employee_name": self.employee_name,
					"previous_ctc": 0,
					"new_ctc": flt(self.ctc),
					"previous_net_salary": 0,
					"new_net_salary": flt(self.net_salary),
					"changed_by": user,
					"changed_by_name": user_name,
					"changed_at": frappe.utils.now_datetime(),
					"reason": getattr(self.flags, "salary_change_reason", None) or "Initial CTC Setup"
				}).insert(ignore_permissions=True)
			return

		# 1. Track Skill / Skill Level Change
		skill_changed = (old_doc.skill or "") != (self.skill or "")
		level_changed = (old_doc.skill_level or "") != (self.skill_level or "")
		if skill_changed or level_changed:
			default_reason = "Skill updated" if skill_changed else "Skill Level updated"
			frappe.get_doc({
				"doctype": "Employee Skill History",
				"employee": self.name,
				"employee_name": self.employee_name,
				"from_skill": old_doc.skill,
				"from_skill_level": old_doc.skill_level,
				"to_skill": self.skill,
				"to_skill_level": self.skill_level,
				"changed_by": user,
				"changed_by_name": user_name,
				"changed_at": frappe.utils.now_datetime(),
				"reason": getattr(self.flags, "skill_change_reason", None) or default_reason
			}).insert(ignore_permissions=True)

		# 2. Track Salary Change
		changes = []
		old_earnings = {row.component_name: flt(row.amount) for row in (old_doc.earnings or []) if row.component_name}
		new_earnings = {row.component_name: flt(row.amount) for row in (self.earnings or []) if row.component_name}

		old_deductions = {row.component_name: flt(row.amount) for row in (old_doc.deductions or []) if row.component_name}
		new_deductions = {row.component_name: flt(row.amount) for row in (self.deductions or []) if row.component_name}

		has_ctc_change = flt(old_doc.ctc) != flt(self.ctc)
		has_net_change = flt(old_doc.net_salary) != flt(self.net_salary)
		has_component_change = False

		# Compare earnings
		all_earning_names = list(dict.fromkeys(list(old_earnings.keys()) + list(new_earnings.keys())))
		for comp in all_earning_names:
			old_val = old_earnings.get(comp, 0.0)
			new_val = new_earnings.get(comp, 0.0)
			if comp not in old_earnings:
				changes.append({
					"component": comp,
					"category": "Earning",
					"change_type": "added",
					"old_amount": 0.0,
					"new_amount": new_val,
					"diff": new_val
				})
				has_component_change = True
			elif comp not in new_earnings:
				changes.append({
					"component": comp,
					"category": "Earning",
					"change_type": "removed",
					"old_amount": old_val,
					"new_amount": 0.0,
					"diff": -old_val
				})
				has_component_change = True
			elif old_val != new_val:
				changes.append({
					"component": comp,
					"category": "Earning",
					"change_type": "modified",
					"old_amount": old_val,
					"new_amount": new_val,
					"diff": new_val - old_val
				})
				has_component_change = True

		# Compare deductions
		all_deduction_names = list(dict.fromkeys(list(old_deductions.keys()) + list(new_deductions.keys())))
		for comp in all_deduction_names:
			old_val = old_deductions.get(comp, 0.0)
			new_val = new_deductions.get(comp, 0.0)
			if comp not in old_deductions:
				changes.append({
					"component": comp,
					"category": "Deduction",
					"change_type": "added",
					"old_amount": 0.0,
					"new_amount": new_val,
					"diff": new_val
				})
				has_component_change = True
			elif comp not in new_deductions:
				changes.append({
					"component": comp,
					"category": "Deduction",
					"change_type": "removed",
					"old_amount": old_val,
					"new_amount": 0.0,
					"diff": -old_val
				})
				has_component_change = True
			elif old_val != new_val:
				changes.append({
					"component": comp,
					"category": "Deduction",
					"change_type": "modified",
					"old_amount": old_val,
					"new_amount": new_val,
					"diff": new_val - old_val
				})
				has_component_change = True

		if has_ctc_change or has_net_change or has_component_change:
			summary_items = []
			if has_ctc_change:
				summary_items.append(f"CTC: ₹{flt(old_doc.ctc):,.2f} ➔ ₹{flt(self.ctc):,.2f}")
			if has_net_change:
				summary_items.append(f"Net Salary: ₹{flt(old_doc.net_salary):,.2f} ➔ ₹{flt(self.net_salary):,.2f}")
			for ch in changes:
				if ch["change_type"] == "added":
					summary_items.append(f"+{ch['component']}: ₹{ch['new_amount']:,.2f}")
				elif ch["change_type"] == "removed":
					summary_items.append(f"-{ch['component']}: ₹{ch['old_amount']:,.2f}")
				else:
					summary_items.append(f"{ch['component']}: ₹{ch['old_amount']:,.2f} ➔ ₹{ch['new_amount']:,.2f}")

			changed_components_summary = ", ".join(summary_items)

			frappe.get_doc({
				"doctype": "Employee Salary History",
				"employee": self.name,
				"employee_name": self.employee_name,
				"previous_ctc": flt(old_doc.ctc),
				"new_ctc": flt(self.ctc),
				"previous_net_salary": flt(old_doc.net_salary),
				"new_net_salary": flt(self.net_salary),
				"changed_components": changed_components_summary,
				"component_details": json.dumps(changes),
				"changed_by": user,
				"changed_by_name": user_name,
				"changed_at": frappe.utils.now_datetime(),
				"reason": getattr(self.flags, "salary_change_reason", None) or "Salary revised"
			}).insert(ignore_permissions=True)


	def on_trash(self):
		self.delete_user_permissions()

	def manage_user_permissions(self):
		old_doc = self.get_doc_before_save()
		old_user = old_doc.user if old_doc else None

		if old_user and old_user != self.user:
			# User changed or cleared, delete old permission
			frappe.db.delete("User Permission", {
				"user": old_user,
				"allow": "Employee",
				"for_value": self.name
			})

			if old_user not in ("Administrator", "Guest"):
				frappe.sessions.clear_sessions(user=old_user, force=True)
				if (
					not self.user
					and not frappe.db.exists("Employee", {"user": old_user, "name": ["!=", self.name]})
				):
					frappe.db.set_value("User", old_user, "enabled", 0)

		if self.user:
			user_roles = frappe.get_roles(self.user)
			if "Employee" in user_roles:
				# Create or ensure new permission exists only if the user has the 'Employee' role
				if not frappe.db.exists("User Permission", {"user": self.user, "allow": "Employee", "for_value": self.name}):
					frappe.get_doc({
						"doctype": "User Permission",
						"user": self.user,
						"allow": "Employee",
						"for_value": self.name
					}).insert(ignore_permissions=True)
			else:
				# If user does NOT have Employee role (e.g. HR, System Manager, Administrator),
				# remove any existing Employee user permission so they are not restricted
				frappe.db.delete("User Permission", {
					"user": self.user,
					"allow": "Employee",
					"for_value": self.name
				})

	def delete_user_permissions(self):
		frappe.db.delete("User Permission", {
			"allow": "Employee",
			"for_value": self.name
		})


def _is_exempt_from_employee_login_check(user_name):
	if not user_name or user_name in ("Administrator", "Guest"):
		return True
	roles = frappe.get_roles(user_name)
	if "Employee" not in roles:
		return True
	if any(r in roles for r in ("System Manager", "HR", "HR Manager", "HR User")):
		return True
	return False


def validate_employee_user_access(user_name):
	"""Ensure users with the Employee role are enabled and linked to an Employee via Employee.user."""
	if _is_exempt_from_employee_login_check(user_name):
		return

	is_enabled = frappe.db.get_value("User", user_name, "enabled")
	has_employee_link = frappe.db.exists("Employee", {"user": user_name})
	if not is_enabled or not has_employee_link:
		frappe.throw(
			frappe._("Login is not allowed. Your User Login ID must be enabled and linked in Employee Details."),
			frappe.AuthenticationError,
		)


def validate_user_before_login(login_manager=None):
	"""Before password authentication, reject disabled or unlinked Employee users with 'User does not exist'."""
	usr = (frappe.form_dict.get("usr") or "").strip()
	if not usr:
		return

	user_name = frappe.db.get_value("User", usr, "name") or frappe.db.get_value("User", {"username": usr}, "name")
	if not user_name:
		frappe.throw(frappe._("User does not exist"), frappe.AuthenticationError)

	is_enabled = frappe.db.get_value("User", user_name, "enabled")
	if not is_enabled:
		frappe.throw(frappe._("User does not exist"), frappe.AuthenticationError)

	if not _is_exempt_from_employee_login_check(user_name):
		has_employee_link = frappe.db.exists("Employee", {"user": user_name})
		if not has_employee_link:
			frappe.throw(frappe._("User does not exist"), frappe.AuthenticationError)


def validate_employee_user_on_login(login_manager):
	"""Block login at post_login if an Employee-role user is disabled or unlinked."""
	user_name = getattr(login_manager, "user", None)
	validate_employee_user_access(user_name)


def validate_employee_user_on_request():
	"""Block active sessions if an Employee-role user becomes disabled or unlinked."""
	user_name = getattr(frappe.session, "user", None)
	if _is_exempt_from_employee_login_check(user_name):
		return

	is_enabled = frappe.db.get_value("User", user_name, "enabled")
	has_employee_link = frappe.db.exists("Employee", {"user": user_name})
	if not is_enabled or not has_employee_link:
		frappe.sessions.clear_sessions(user=user_name, force=True)
		frappe.throw(
			frappe._("Session terminated. Your User Login ID must be enabled and linked in Employee Details."),
			frappe.AuthenticationError,
		)


def sync_user_permissions_on_user_update(doc, method=None):
	"""
	When a User document is updated, sync their Employee User Permissions based on their roles.
	If user has the 'Employee' role, ensure User Permission exists for their linked Employee doc(s).
	If user does not have the 'Employee' role (e.g. HR, System Manager), remove Employee User Permission.
	"""
	user_email = doc.name
	if not frappe.utils.cint(getattr(doc, "enabled", 1)):
		frappe.sessions.clear_sessions(user=user_email, force=True)

	linked_employees = frappe.db.get_all("Employee", filters={"user": user_email}, pluck="name")
	if not linked_employees:
		return

	user_roles = frappe.get_roles(user_email)
	is_employee_role = "Employee" in user_roles

	for emp_name in linked_employees:
		if is_employee_role:
			if not frappe.db.exists("User Permission", {"user": user_email, "allow": "Employee", "for_value": emp_name}):
				frappe.get_doc({
					"doctype": "User Permission",
					"user": user_email,
					"allow": "Employee",
					"for_value": emp_name
				}).insert(ignore_permissions=True)
		else:
			frappe.db.delete("User Permission", {
				"user": user_email,
				"allow": "Employee",
				"for_value": emp_name
			})


def cleanup_non_employee_user_permissions():
	"""
	One-time cleanup: remove 'Employee' User Permissions for any users who do not have the 'Employee' role.
	"""
	perms = frappe.db.get_all("User Permission", filters={"allow": "Employee"}, fields=["name", "user", "for_value"])
	removed = []
	for p in perms:
		roles = frappe.get_roles(p.user)
		if "Employee" not in roles:
			frappe.db.delete("User Permission", {"name": p.name})
			removed.append(p)
	frappe.db.commit()
	return f"Cleaned up {len(removed)} invalid User Permission records: {removed}"

