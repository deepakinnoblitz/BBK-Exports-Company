frappe.listview_settings["Attendance"] = {
	onload(listview) {
		listview.page.add_inner_button(__("Recalculate Attendance"), () => {
			const dialog = new frappe.ui.Dialog({
				title: __("Recalculate Attendance"),
				fields: [
					{
						fieldname: "from_date",
						fieldtype: "Date",
						label: __("From Date"),
						reqd: 1,
						default: frappe.datetime.get_today(),
					},
					{
						fieldname: "to_date",
						fieldtype: "Date",
						label: __("To Date"),
						reqd: 1,
						default: frappe.datetime.get_today(),
					},
					{
						fieldname: "employee",
						fieldtype: "Link",
						label: __("Employee"),
						options: "Employee",
					},
					{
						fieldname: "status",
						fieldtype: "Select",
						label: __("Status"),
						options: "All\nPresent\nHalf Day\nAbsent\nMissing\nOn Leave",
						default: "All",
					},
				],
				primary_action_label: __("Recalculate"),
				primary_action(values) {
					if (values.from_date > values.to_date) {
						frappe.msgprint(__("To Date must be on or after From Date."));
						return;
					}
					dialog.hide();
					frappe.call({
						method: "company.company.doctype.attendance.attendance.recalculate_attendance",
						args: {
							from_date: values.from_date,
							to_date: values.to_date,
							employee: values.employee || null,
							status: values.status || "All",
						},
						freeze: true,
						freeze_message: __("Recalculating Attendance..."),
						callback(r) {
							if (r.message) {
								const { total, updated } = r.message;
								frappe.show_alert({
									message: __("Recalculated {0} of {1} Attendance record(s).", [updated, total]),
									indicator: "green",
								});
								listview.refresh();
							}
						},
					});
				},
			});
			dialog.show();
		});
	},
};
