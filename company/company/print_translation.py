import re

import frappe

PAYROLL_ACRONYMS = {
	r"\bPF\b": "Provident Fund",
	r"\bEPF\b": "Employees Provident Fund",
	r"\bESI\b": "Employees State Insurance",
	r"\bPT\b": "Professional Tax",
	r"\bProf\.?\s*Tax\b": "Professional Tax",
	r"\bLOP\b": "Loss of Pay",
	r"\bHRA\b": "House Rent Allowance",
	r"\bDA\b": "Dearness Allowance",
	r"\bOT\b": "Overtime",
	r"\bCL\b": "Casual Leave",
	r"\bEL\b": "Earned Leave",
	r"\bDOJ\b": "Date of Joining",
	r"\bDOB\b": "Date of Birth",
	r"\bLWF\b": "Labour Welfare Fund",
	r"\bTDS\b": "Tax Deducted at Source",
}


def _normalize_payroll_text(text: str) -> str:
	normalized = str(text or "").strip()
	for pattern, replacement in PAYROLL_ACRONYMS.items():
		normalized = re.sub(pattern, replacement, normalized, flags=re.IGNORECASE)
	return normalized


def _ensure_language_exists(lang: str) -> bool:
	if frappe.db.exists("Language", lang):
		return True
	return False


@frappe.whitelist()
def translate_pay_label(text=None, lang="ta"):
	"""Translate a payroll label into `lang` ('ta', 'bn', etc.) using Translation cache + deep-translator."""
	if text is None or text.__class__.__name__.endswith("Undefined"):
		return ""
	source = str(text).strip()
	if not source:
		return ""

	target_lang = (lang or "ta").strip().lower()
	cache_key = f"print_pay_label::{target_lang}::{source}"
	cached = frappe.cache().get_value(cache_key)
	if cached:
		return cached

	# 1. Check Frappe's Translation DocType cache
	existing = frappe.db.get_value(
		"Translation",
		{"source_text": source, "language": target_lang},
		"translated_text",
	)
	if existing:
		frappe.cache().set_value(cache_key, existing)
		return existing

	# 2. Auto-translate via deep-translator (GoogleTranslator -> MyMemoryTranslator fallback)
	translated = ""
	normalized = _normalize_payroll_text(source)
	try:
		from deep_translator import GoogleTranslator

		translated = (GoogleTranslator(source="en", target=target_lang).translate(normalized) or "").strip()
	except Exception:
		translated = ""

	if not translated or translated.lower() == normalized.lower() or translated.lower() == source.lower():
		try:
			from deep_translator import MyMemoryTranslator

			mm_target = "ta-IN" if target_lang == "ta" else ("bn-IN" if target_lang == "bn" else target_lang)
			translated = (MyMemoryTranslator(source="en-IN", target=mm_target).translate(normalized) or "").strip()
		except Exception:
			translated = ""

	if not translated:
		return source

	# 3. Persist to Frappe Translation DocType so repeat prints are instant and offline-safe
	try:
		if _ensure_language_exists(target_lang):
			frappe.get_doc(
				{
					"doctype": "Translation",
					"source_text": source,
					"language": target_lang,
					"translated_text": translated,
				}
			).insert(ignore_permissions=True)
	except Exception:
		pass

	frappe.cache().set_value(cache_key, translated)
	return translated
