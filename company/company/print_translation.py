import frappe


def _is_valid_target_script(text: str, target_lang: str) -> bool:
	"""Ensure NLP output actually matches the requested script (e.g. no Devanagari in Tamil)."""
	if not text:
		return False
	if target_lang == "ta":
		has_tamil = any("\u0b80" <= ch <= "\u0bff" for ch in text)
		has_other_indic = any(("\u0900" <= ch <= "\u097f") or ("\u0980" <= ch <= "\u09ff") for ch in text)
		return has_tamil and not has_other_indic
	if target_lang == "bn":
		has_bengali = any("\u0980" <= ch <= "\u09ff" for ch in text)
		has_other_indic = any(("\u0900" <= ch <= "\u097f") or ("\u0b80" <= ch <= "\u0bff") for ch in text)
		return has_bengali and not has_other_indic
	return True


def _ensure_language_exists(lang: str) -> bool:
	return bool(frappe.db.exists("Language", lang))


@frappe.whitelist()
def translate_pay_label(text=None, lang="ta"):
	"""Translate a label into `lang` ('ta', 'bn', etc.) using Translation cache + pure NLP."""
	if text is None or text.__class__.__name__.endswith("Undefined"):
		return ""
	source = str(text).strip()
	if not source:
		return ""

	target_lang = (lang or "ta").strip().lower()
	cache_key = f"print_pay_label::{target_lang}::{source}"
	cached = frappe.cache().get_value(cache_key)
	if cached and _is_valid_target_script(cached, target_lang):
		return cached

	# 1. Check Frappe's Translation DocType cache
	existing = frappe.db.get_value(
		"Translation",
		{"source_text": source, "language": target_lang},
		"translated_text",
	)
	if existing and _is_valid_target_script(existing, target_lang):
		frappe.cache().set_value(cache_key, existing)
		return existing

	# 2. Pure NLP auto-translation via deep-translator (GoogleTranslator -> MyMemoryTranslator fallback)
	translated = ""
	try:
		from deep_translator import GoogleTranslator

		candidate = (GoogleTranslator(source="en", target=target_lang).translate(source) or "").strip()
		if _is_valid_target_script(candidate, target_lang):
			translated = candidate
	except Exception:
		translated = ""

	if not translated or translated.lower() == source.lower():
		try:
			from deep_translator import MyMemoryTranslator

			mm_target = "ta-IN" if target_lang == "ta" else ("bn-IN" if target_lang == "bn" else target_lang)
			candidate = (MyMemoryTranslator(source="en-IN", target=mm_target).translate(source) or "").strip()
			if _is_valid_target_script(candidate, target_lang):
				translated = candidate
		except Exception:
			translated = ""

	if not translated:
		return source

	# 3. Persist valid translation to Frappe Translation DocType so repeat prints are instant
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
