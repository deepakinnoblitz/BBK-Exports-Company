import json

import frappe

TARGET_NAME = "North Indian Worker"
LEGACY_NAMES = ("North Indian", "North Indian - Non CTC", "North Indian - CTC")
LEGACY_LOWER = {name.lower() for name in LEGACY_NAMES}


def _normalize_value(val):
	if isinstance(val, str) and val.strip().lower() in LEGACY_LOWER:
		return TARGET_NAME
	return val


def execute():
	# 1. Rename or create Employee Type "North Indian Worker"
	target_exists = bool(frappe.db.exists("Employee Type", TARGET_NAME))

	for old_name in LEGACY_NAMES:
		if not frappe.db.exists("Employee Type", old_name):
			continue
		if not target_exists:
			frappe.rename_doc("Employee Type", old_name, TARGET_NAME, force=True, merge=False)
			target_exists = True
		else:
			frappe.rename_doc("Employee Type", old_name, TARGET_NAME, force=True, merge=True)

	if not target_exists:
		doc = frappe.get_doc({
			"doctype": "Employee Type",
			"employee_type": TARGET_NAME,
			"category_type": "General",
		})
		doc.insert(ignore_permissions=True)
	else:
		frappe.db.set_value(
			"Employee Type",
			TARGET_NAME,
			{"employee_type": TARGET_NAME, "category_type": "General"},
			update_modified=False,
		)

	# 2. Update any remaining Employee or Salary Slip records referencing legacy names
	frappe.db.sql(
		"UPDATE `tabEmployee` SET employee_type = %s WHERE employee_type IN %s",
		(TARGET_NAME, LEGACY_NAMES),
	)
	frappe.db.sql(
		"UPDATE `tabSalary Slip` SET employee_type = %s WHERE employee_type IN %s",
		(TARGET_NAME, LEGACY_NAMES),
	)

	# 3. Update HRMS Settings JSON rule/list fields if they reference legacy names
	if frappe.db.exists("DocType", "HRMS Settings"):
		meta = frappe.get_meta("HRMS Settings")
		rule_fields = (
			"other_overtime_rules",
			"other_statutory_rules",
			"custom_pt_rules",
			"custom_statutory_rules",
			"lwf_applicable_employee_types",
			"tds_applicable_employee_types",
		)
		for fieldname in rule_fields:
			if not meta.has_field(fieldname):
				continue
			raw = frappe.db.get_single_value("HRMS Settings", fieldname)
			if not raw:
				continue
			try:
				parsed = json.loads(raw) if isinstance(raw, str) else raw
			except Exception:
				continue
			if not isinstance(parsed, list):
				continue

			changed = False
			for idx, item in enumerate(parsed):
				if isinstance(item, str):
					new_val = _normalize_value(item)
					if new_val != item:
						parsed[idx] = new_val
						changed = True
				elif isinstance(item, dict) and "employee_type" in item:
					new_val = _normalize_value(item.get("employee_type"))
					if new_val != item.get("employee_type"):
						item["employee_type"] = new_val
						changed = True

			if changed:
				frappe.db.set_single_value(
					"HRMS Settings",
					fieldname,
					json.dumps(parsed),
					update_modified=False,
				)

	frappe.db.commit()
