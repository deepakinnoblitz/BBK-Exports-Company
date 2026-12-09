// Copyright (c) 2026, deepak and contributors
// For license information, please see license.txt

const PT_CATEGORY_PREFIXES = [
	"staff_ctc_",
	"staff_non_ctc_",
	"workers_",
	"drivers_",
	"north_indian_",
];

const DEFAULT_PT_SLABS_JSON = JSON.stringify([
	{ from_amount: 0, to_amount: 20000, tax_amount: 0 },
	{ from_amount: 20001, to_amount: 30000, tax_amount: 155 },
	{ from_amount: 30001, to_amount: 45000, tax_amount: 375 },
	{ from_amount: 45001, to_amount: 60000, tax_amount: 750 },
	{ from_amount: 60001, to_amount: 75000, tax_amount: 1115 },
	{ from_amount: 75001, to_amount: null, tax_amount: 1250 },
]);

const ptHandlers = {};
PT_CATEGORY_PREFIXES.forEach((prefix) => {
	ptHandlers[`${prefix}enable_pt`] = function (frm) {
		if (frm.doc[`${prefix}enable_pt`]) {
			frm.set_value(`${prefix}pt_deduction_frequency`, "Half-Yearly Deduction");
			frm.set_value(`${prefix}pt_half_yearly_months`, "April, September");
			frm.set_value(`${prefix}pt_deduction_component`, "Prof.Tax");
			frm.set_value(`${prefix}pt_slabs`, DEFAULT_PT_SLABS_JSON);
		}
	};
	ptHandlers[`${prefix}enable_auto_pf`] = function (frm) {
		if (frm.doc[`${prefix}enable_auto_pf`]) {
			frm.set_value(`${prefix}apply_pf_ceiling`, 1);
			frm.set_value(`${prefix}employee_pf_rate`, 12);
			frm.set_value(`${prefix}pf_wage_ceiling`, 15000);
			frm.set_value(`${prefix}employee_pf_max_amount`, 1800);
			frm.set_value(`${prefix}pf_wage_basis`, '["Basic Pay", "DA"]');
			frm.set_value(`${prefix}pf_deduction_component`, "PF");
		}
	};
	ptHandlers[`${prefix}enable_auto_esi`] = function (frm) {
		if (frm.doc[`${prefix}enable_auto_esi`]) {
			frm.set_value(`${prefix}employee_esi_rate`, 0.75);
			frm.set_value(`${prefix}esi_wage_ceiling`, 21000);
			frm.set_value(`${prefix}esi_rounding_method`, "Round Up to Next Rupee (ROUNDUP / CEIL)");
			frm.set_value(`${prefix}esi_deduction_component`, "ESI");
		}
	};
	ptHandlers[`${prefix}enable_employee_tea_deduction`] = function (frm) {
		if (frm.doc[`${prefix}enable_employee_tea_deduction`]) {
			frm.set_value(`${prefix}employee_tea_deduction_per_day`, 0);
			frm.set_value(`${prefix}tea_deduction_component`, "Tea Deduction");
		}
	};
	ptHandlers[`${prefix}enable_employee_canteen_deduction`] = function (frm) {
		if (frm.doc[`${prefix}enable_employee_canteen_deduction`]) {
			frm.set_value(`${prefix}employee_canteen_deduction_per_meal`, 0);
			frm.set_value(`${prefix}canteen_deduction_component`, "Canteen Deduction");
		}
	};
	ptHandlers[`${prefix}enable_bonus_provision`] = function (frm) {
		if (frm.doc[`${prefix}enable_bonus_provision`]) {
			frm.set_value(`${prefix}bonus_provision_rate`, 8.33);
		}
	};
	ptHandlers[`${prefix}enable_el_provision`] = function (frm) {
		if (frm.doc[`${prefix}enable_el_provision`]) {
			frm.set_value(`${prefix}el_provision_days_per_year`, 15.6);
		}
	};
	ptHandlers[`${prefix}enable_tea_allowance`] = function (frm) {
		if (frm.doc[`${prefix}enable_tea_allowance`]) {
			frm.set_value(`${prefix}tea_allowance_per_day`, prefix.includes("staff") ? 14 : 5);
		}
	};
	ptHandlers[`${prefix}enable_lunch_allowance`] = function (frm) {
		if (frm.doc[`${prefix}enable_lunch_allowance`]) {
			frm.set_value(`${prefix}lunch_allowance_per_meal`, 50);
		}
	};
	ptHandlers[`${prefix}enable_employer_statutory`] = function (frm) {
		if (frm.doc[`${prefix}enable_employer_statutory`]) {
			frm.set_value(`${prefix}employer_pf_rate`, 12);
			frm.set_value(`${prefix}employer_pf_wage_ceiling`, 15000);
			frm.set_value(`${prefix}employer_pf_max_amount`, 1800);
			frm.set_value(`${prefix}pf_admin_rate`, 0.5);
			frm.set_value(`${prefix}edli_rate`, 0.5);
			if (frm.fields_dict[`${prefix}pf_admin_edli_basis`]) {
				frm.set_value(`${prefix}pf_admin_edli_basis`, "Statutory PF Wage (Capped at Ceiling)");
			}
			frm.set_value(`${prefix}employer_esi_rate`, 3.25);
		}
	};
});

Object.assign(ptHandlers, {
	workers_enable_overtime(frm) {
		if (frm.doc.workers_enable_overtime) {
			frm.set_value("workers_ot_rate_multiplier", 2.0);
			frm.set_value("workers_attendance_bonus", 1500);
		}
	},
	drivers_enable_overtime(frm) {
		if (frm.doc.drivers_enable_overtime) {
			frm.set_value("drivers_ot_rate_multiplier", 2.0);
		}
	},
	north_indian_enable_overtime(frm) {
		if (frm.doc.north_indian_enable_overtime) {
			frm.set_value("north_indian_ot_rate", 100);
		}
	},
	enable_lwf(frm) {
		if (frm.doc.enable_lwf) {
			frm.set_value("lwf_deduction_component", "Labour Welfare Fund");
			frm.set_value("lwf_state", "Tamil Nadu");
			frm.set_value("lwf_deduction_month", "December");
			frm.set_value("lwf_remittance_deadline", "31st January");
			frm.set_value("lwf_employee_contribution", 20.0);
			frm.set_value("lwf_employer_contribution", 40.0);
			frm.set_value("lwf_govt_contribution", 20.0);
			frm.set_value("lwf_salary_ceiling", 25000.0);
			frm.set_value("lwf_deduction_frequency", "Annual (Once per Year)");
			frm.set_value(
				"lwf_applicable_categories",
				'["staff_ctc", "staff_non_ctc", "workers", "north_indian", "drivers"]'
			);
			frm.set_value("lwf_wage_basis", '["Basic Pay", "DA", "Other Allowance"]');
		}
	},
	enable_tds(frm) {
		if (frm.doc.enable_tds) {
			frm.set_value("tds_default_regime", "New Tax Regime u/s 115BAC");
			frm.set_value("tds_active_financial_year", "2026-2027");
			frm.set_value("tds_deduction_component", "TDS");
			frm.set_value("tds_standard_deduction_new", 75000);
			frm.set_value("tds_standard_deduction_old", 50000);
			frm.set_value("tds_rebate_limit_87a_new", 1200000);
			frm.set_value("tds_rebate_limit_87a_old", 500000);
			frm.set_value("tds_enable_marginal_relief", 1);
			frm.set_value("tds_cess_rate", 4.0);
			frm.set_value(
				"tds_new_regime_slabs",
				'[{"from_amount": 0, "to_amount": 400000, "rate_percent": 0}, {"from_amount": 400001, "to_amount": 800000, "rate_percent": 5}, {"from_amount": 800001, "to_amount": 1200000, "rate_percent": 10}, {"from_amount": 1200001, "to_amount": 1600000, "rate_percent": 15}, {"from_amount": 1600001, "to_amount": 2000000, "rate_percent": 20}, {"from_amount": 2000001, "to_amount": 2400000, "rate_percent": 25}, {"from_amount": 2400001, "to_amount": null, "rate_percent": 30}]'
			);
			frm.set_value(
				"tds_old_regime_slabs",
				'[{"from_amount": 0, "to_amount": 250000, "rate_percent": 0}, {"from_amount": 250001, "to_amount": 500000, "rate_percent": 5}, {"from_amount": 500001, "to_amount": 1000000, "rate_percent": 20}, {"from_amount": 1000001, "to_amount": null, "rate_percent": 30}]'
			);
		}
	},
});

frappe.ui.form.on("HRMS Settings", {
	...ptHandlers,
	refresh(frm) {
		const btn = frm.add_custom_button(__("Reset Salary Slip Settings"), () => {
			frappe.confirm(
				__(
					"Reset all Salary Slip Settings (General Calculation, LWF, TDS, Staff - CTC, Staff - Non CTC, Workers, Drivers, North Indian Worker, and Custom Rules) to their default values? Logo/Branding, Dashboard, Notifications, Currency, Call, and Sidebar settings will not be changed."
				),
				() => {
					frappe.call({
						method: "company.company.doctype.hrms_settings.hrms_settings.reset_salary_slip_settings",
						freeze: true,
						freeze_message: __("Resetting Salary Slip Settings..."),
						callback(r) {
							if (!r.exc) {
								frm.reload_doc();
								frappe.show_alert({
									message: __("Salary Slip Settings reset to defaults ({0} fields).", [
										r.message?.reset_count || 0,
									]),
									indicator: "green",
								});
							}
						},
					});
				}
			);
		});
		if (btn) {
			btn.addClass("btn-danger");
		}
	},
});
