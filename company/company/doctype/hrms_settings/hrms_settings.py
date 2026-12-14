from posixpath import splitext
from urllib.parse import unquote, urlparse

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from company.company.tds import MAX_CESS_RATE_PERCENT, validate_tds_slabs

DEFAULT_COMPANY_NAME = "BBK EXPORTS"
MAX_COMPANY_NAME_LENGTH = 140
ALLOWED_LOGO_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico"}


def is_safe_logo_url(url: str | None, allow_private: bool = False) -> bool:
	"""Validate that a logo URL is a safe relative upload/asset path or http(s) URL."""
	if not url:
		return False

	trimmed = str(url).strip()
	if not trimmed or any(ord(ch) < 32 for ch in trimmed):
		return False

	parsed = urlparse(trimmed)
	if parsed.scheme:
		if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
			return False
		return True

	# Block protocol-relative URLs (//evil.example) and traversal segments
	if trimmed.startswith("//") or ".." in unquote(trimmed):
		return False

	allowed_prefixes = ["/files/", "/assets/"]
	if allow_private:
		allowed_prefixes.append("/private/files/")

	if not any(trimmed.startswith(prefix) for prefix in allowed_prefixes):
		return False

	_, ext = splitext(parsed.path.lower())
	if ext and ext not in ALLOWED_LOGO_EXTENSIONS:
		return False

	return True


def resolve_company_name(singles: dict) -> str:
	"""Return configured Company Name, distinguishing unset (None) from intentionally cleared ('')."""
	if "company_name" not in singles or singles.get("company_name") is None:
		return DEFAULT_COMPANY_NAME
	return str(singles.get("company_name")).strip()


def get_public_branding() -> dict[str, str]:
	"""Return strictly public branding fields without exposing private HRMS Settings."""
	singles = frappe.db.get_singles_dict("HRMS Settings")
	raw_logo = (singles.get("app_logo") or "").strip()
	# Never return /private/files/* or unsafe URLs to unauthenticated callers
	app_logo = raw_logo if is_safe_logo_url(raw_logo, allow_private=False) else ""
	company_name = resolve_company_name(singles)
	return {
		"app_logo": app_logo,
		"company_name": company_name,
	}


def get_email_branding() -> dict[str, str]:
	"""Return absolute logo URL, company name, and HTML snippets for emails."""
	branding = get_public_branding()
	company_name = branding["company_name"] or DEFAULT_COMPANY_NAME
	app_logo = branding["app_logo"]
	logo_url = frappe.utils.get_url(app_logo) if app_logo else ""
	escaped_name = frappe.utils.escape_html(company_name)
	escaped_logo = frappe.utils.escape_html(logo_url)

	logo_img_html = (
		f'<img src="{escaped_logo}" alt="{escaped_name}" '
		'style="max-height: 36px; max-width: 140px; width: auto; display: inline-block; vertical-align: middle;" />'
		if logo_url
		else ""
	)

	brand_bar_html = (
		'<div style="background: #ffffff; padding: 14px 24px; border-bottom: 1px solid #e5e7eb; text-align: center;">'
		f'{logo_img_html}'
		f'<span style="font-size: 16px; font-weight: 700; color: #111827; vertical-align: middle; margin-left: {"10px" if logo_img_html else "0"};">{escaped_name}</span>'
		'</div>'
	)

	return {
		"company_name": company_name,
		"app_logo": app_logo,
		"logo_url": logo_url,
		"logo_img_html": logo_img_html,
		"brand_bar_html": brand_bar_html,
	}


def get_welcome_email_subject() -> str:
	"""Return branded Welcome Email subject for Frappe's welcome_email hook."""
	branding = get_email_branding()
	return _("Welcome to {0}").format(branding["company_name"])


def ensure_hr_website_settings_permission():
	"""Grant HR role read/write permission on Website Settings if not already present."""
	try:
		from frappe.permissions import add_permission, update_permission_property

		if not frappe.db.exists("Role", "HR"):
			return
		existing = frappe.get_all(
			"Custom DocPerm",
			filters={"parent": "Website Settings", "role": "HR", "permlevel": 0},
			fields=["name", "read", "write"],
			limit=1,
		)
		if not existing:
			add_permission("Website Settings", "HR", 0)
		update_permission_property("Website Settings", "HR", 0, "read", 1)
		update_permission_property("Website Settings", "HR", 0, "write", 1)
	except Exception:
		frappe.log_error(
			message=frappe.get_traceback(),
			title="Failed to ensure HR permission on Website Settings",
		)


class HRMSSettings(Document):
	"""Single DocType storing organization branding and HRMS configuration."""

	def validate(self):
		self._validate_company_name()
		self._validate_and_publish_app_logo()
		self._validate_tds_settings()
		self._validate_ot_multipliers()

	def on_update(self):
		self._sync_website_settings_branding()

	def _sync_website_settings_branding(self):
		"""Sync Company Name and Application Logo to Website Settings for Welcome & system emails."""
		try:
			ws = frappe.get_single("Website Settings")
			company_name = (self.company_name or "").strip() or DEFAULT_COMPANY_NAME
			app_logo = (self.app_logo or "").strip()
			ws.app_name = company_name
			if app_logo:
				ws.app_logo = app_logo
				escaped_name = frappe.utils.escape_html(company_name)
				escaped_logo = frappe.utils.escape_html(app_logo)
				ws.brand_html = (
					f'<img src="{escaped_logo}" alt="{escaped_name}" style="max-height: 28px; vertical-align: middle; margin-right: 8px;" />'
					f'<span>{escaped_name}</span>'
				)
			else:
				ws.brand_html = frappe.utils.escape_html(company_name)
			ws.save(ignore_permissions=True)
		except Exception:
			frappe.log_error(
				message=frappe.get_traceback(),
				title="Failed to sync branding to Website Settings",
			)

	def _validate_tds_settings(self):
		non_negative_fields = [
			("tds_standard_deduction_new", _("Standard Deduction (New Regime)")),
			("tds_standard_deduction_old", _("Standard Deduction (Old Regime)")),
			("tds_rebate_limit_87a_new", _("Section 87A Rebate Threshold (New Regime)")),
			("tds_rebate_limit_87a_old", _("Section 87A Rebate Threshold (Old Regime)")),
		]
		for fieldname, label in non_negative_fields:
			val = getattr(self, fieldname, None)
			if val is not None and flt(val) < 0:
				frappe.throw(_("{0} cannot be negative.").format(label))

		cess_val = getattr(self, "tds_cess_rate", None)
		if cess_val is not None and (flt(cess_val) < 0 or flt(cess_val) > MAX_CESS_RATE_PERCENT):
			frappe.throw(
				_("Health & Education Cess (%) must be between 0 and {0}.").format(MAX_CESS_RATE_PERCENT)
			)

		validate_tds_slabs(getattr(self, "tds_new_regime_slabs", None), _("New Tax Regime Slabs"))
		validate_tds_slabs(getattr(self, "tds_old_regime_slabs", None), _("Old Tax Regime Slabs"))

	def _validate_ot_multipliers(self):
		for fieldname, label in [
			("workers_ot_rate_multiplier", _("Workers OT Multiplier")),
			("drivers_ot_rate_multiplier", _("Drivers OT Multiplier")),
		]:
			val = getattr(self, fieldname, None)
			if val is not None and str(val).strip() != "" and flt(val) < 1:
				frappe.throw(_("{0} must be 1 or greater and cannot be 0.").format(label))

		north_indian_ot = getattr(self, "north_indian_ot_rate", None)
		if north_indian_ot is not None and str(north_indian_ot).strip() != "" and flt(north_indian_ot) <= 0:
			frappe.throw(_("North Indian Worker OT Fixed Rate must be greater than 0."))

		raw_other_rules = getattr(self, "other_overtime_rules", None)
		if raw_other_rules:
			try:
				rules = frappe.parse_json(raw_other_rules) if isinstance(raw_other_rules, str) else raw_other_rules
			except Exception:
				rules = None
			if isinstance(rules, list):
				for rule in rules:
					if isinstance(rule, dict):
						emp_type = rule.get("employee_type") or _("Other Employee")
						if rule.get("calculation_type") == "fixed":
							fixed_rate = rule.get("fixed_rate")
							if fixed_rate is None or str(fixed_rate).strip() == "" or flt(fixed_rate) <= 0:
								frappe.throw(_("{0} Fixed Rate per Hour must be greater than 0.").format(emp_type))
						else:
							mult = rule.get("multiplier")
							if mult is None or str(mult).strip() == "" or flt(mult) < 1:
								frappe.throw(_("{0} OT Multiplier must be 1 or greater and cannot be 0.").format(emp_type))

	def _validate_company_name(self):
		if self.company_name is None:
			return
		cleaned = str(self.company_name).strip()
		if len(cleaned) > MAX_COMPANY_NAME_LENGTH:
			frappe.throw(
				_("Company Name cannot exceed {0} characters.").format(MAX_COMPANY_NAME_LENGTH)
			)
		self.company_name = cleaned

	def _validate_and_publish_app_logo(self):
		if not self.app_logo:
			self.app_logo = ""
			return

		cleaned_url = str(self.app_logo).strip()
		if not is_safe_logo_url(cleaned_url, allow_private=True):
			frappe.throw(_("Invalid Application Logo URL. Please upload a valid image file."))

		self.app_logo = cleaned_url
		self._ensure_logo_file_public()

	def _ensure_logo_file_public(self):
		if not self.app_logo.startswith("/private/files/"):
			return

		file_name = frappe.db.get_value(
			"File",
			{"file_url": self.app_logo},
			"name",
		)
		if not file_name:
			return

		file_doc = frappe.get_doc("File", file_name)
		if file_doc.is_private:
			file_doc.is_private = 0
			file_doc.save(ignore_permissions=True)
		if file_doc.file_url:
			self.app_logo = file_doc.file_url


@frappe.whitelist()
def reset_salary_slip_settings():
	"""Reset only Salary Slip Settings fields in HRMS Settings to their DocType defaults."""
	frappe.has_permission("HRMS Settings", "write", throw=True)

	doc = frappe.get_single("HRMS Settings")
	meta = frappe.get_meta("HRMS Settings")

	in_salary_slip_section = False
	layout_types = {"Tab Break", "Section Break", "Column Break"}
	reset_count = 0

	for df in meta.fields:
		if df.fieldname == "salary_slip_tab":
			in_salary_slip_section = True
			continue
		if df.fieldname == "notification_tab":
			break
		if not in_salary_slip_section or df.fieldtype in layout_types:
			continue

		if df.fieldtype in {"Check", "Int"}:
			val = cint(df.default or 0)
		elif df.fieldtype in {"Float", "Currency", "Percent"}:
			val = flt(df.default or 0.0)
		elif df.fieldtype == "Date":
			val = df.default or None
		else:
			val = df.default if df.default is not None else ""

		doc.set(df.fieldname, val)
		reset_count += 1

	doc.save()
	return {"reset_count": reset_count}
