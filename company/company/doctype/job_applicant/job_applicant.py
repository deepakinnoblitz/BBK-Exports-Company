import re
import frappe
from frappe import _
from frappe.model.document import Document


def normalize_phone_key(phone):
    if not phone:
        return ""
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) >= 10:
        return digits[-10:]
    return digits


class JobApplicant(Document):

    def validate(self):
        self.validate_resume_attachment()
        self.validate_phone_number()
        self.validate_unique_email_and_phone_per_job()

    def validate_resume_attachment(self):
        if not self.resume_attachment:
            return

        video_extensions = (
            ".webm", ".mp4", ".mkv", ".mov", ".avi", ".flv",
            ".wmv", ".m4v", ".3gp", ".ogg", ".ogv", ".ts", ".mpg", ".mpeg"
        )
        url_clean = self.resume_attachment.lower().split("?")[0].strip()
        if any(url_clean.endswith(ext) for ext in video_extensions):
            frappe.throw(
                _("Video files are not allowed for resume attachment. Please upload a valid document (PDF, DOC, DOCX, JPG, PNG).")
            )

        file_size = frappe.db.get_value("File", {"file_url": self.resume_attachment}, "file_size")
        if file_size and file_size > 5 * 1024 * 1024:
            frappe.throw(_("Resume attachment file size exceeds 5MB limit. Please upload a file smaller than 5MB."))

    def validate_phone_number(self):
        if not self.phone_number:
            return

        digits = re.sub(r"\D", "", str(self.phone_number))
        raw = str(self.phone_number).strip()
        if raw.startswith("+91") or (digits.startswith("91") and len(digits) > 10):
            national_digits = digits[2:] if digits.startswith("91") else digits
            if len(national_digits) != 10:
                frappe.throw(
                    _("Invalid Phone Number: Mobile number for India (+91) must be exactly 10 digits.")
                )
        elif len(digits) < 8 or len(digits) > 15:
            frappe.throw(_("Invalid Phone Number: Please enter a valid phone number."))

    def validate_unique_email_and_phone_per_job(self):
        if not self.job_title:
            return

        is_existing = bool(self.name and not self.is_new() and frappe.db.exists("Job Applicant", self.name))

        # Resolve matching job openings with the same job title
        matching_openings = [self.job_title]
        actual_title = frappe.db.get_value("Job Opening", self.job_title, "job_title")
        if actual_title:
            same_title_openings = frappe.get_all(
                "Job Opening",
                filters={"job_title": actual_title},
                pluck="name"
            )
            matching_openings.extend(same_title_openings)
        else:
            same_title_openings = frappe.get_all(
                "Job Opening",
                filters={"job_title": self.job_title},
                pluck="name"
            )
            matching_openings.extend(same_title_openings)

        matching_openings = list(set(matching_openings))

        # 1. Validate Email uniqueness for the same job title
        if self.email_id:
            clean_email = self.email_id.strip().lower()
            query = """
                SELECT name, applicant_name, email_id 
                FROM `tabJob Applicant`
                WHERE job_title IN %(openings)s
                AND LOWER(TRIM(email_id)) = %(email)s
            """
            params = {"openings": matching_openings, "email": clean_email}
            if is_existing:
                query += " AND name != %(name)s"
                params["name"] = self.name
            query += " LIMIT 1"

            existing_email = frappe.db.sql(query, params, as_dict=True)
            if existing_email:
                job_display = actual_title or self.job_title
                frappe.throw(
                    _("An applicant with the email '{0}' already exists for job title '{1}'.").format(
                        self.email_id, job_display
                    )
                )

        # 2. Validate Phone Number uniqueness for the same job title
        if self.phone_number:
            phone_key = normalize_phone_key(self.phone_number)
            if phone_key and len(phone_key) >= 10:
                query = """
                    SELECT name, applicant_name, phone_number 
                    FROM `tabJob Applicant`
                    WHERE job_title IN %(openings)s
                """
                params = {"openings": matching_openings}
                if is_existing:
                    query += " AND name != %(name)s"
                    params["name"] = self.name

                existing_applicants = frappe.db.sql(query, params, as_dict=True)
                for applicant in existing_applicants:
                    existing_phone_key = normalize_phone_key(applicant.get("phone_number"))
                    if existing_phone_key == phone_key:
                        job_display = actual_title or self.job_title
                        frappe.throw(
                            _("An applicant with the phone number '{0}' already exists for job title '{1}'.").format(
                                self.phone_number, job_display
                            )
                        )

    def after_insert(self):
        self.notify_hr_on_creation()

    def notify_hr_on_creation(self):
        """Send email to HR when a new Job Applicant is created"""

        from company.company.api import is_hrms_notification_enabled
        if not is_hrms_notification_enabled("job_notification"):
            return

        # Fetch HR email settings
        hr_settings = frappe.get_all(
            "Company Email Settings",
            fields=["hr_email", "hr_cc_emails"],
            limit=1
        )

        if not hr_settings:
            frappe.msgprint("⚠️ No HR Email Settings found in 'Company Email Settings'.")
            return

        hr_email = hr_settings[0].get("hr_email")
        cc_emails = hr_settings[0].get("hr_cc_emails")

        if not hr_email:
            frappe.msgprint("⚠️ HR Email (To) is not configured in 'Company Email Settings'.")
            return

        recipients = [hr_email]
        cc_list = []

        if cc_emails:
            cc_list = [
                email.strip() 
                for email in cc_emails.replace("\n", ",").split(",") 
                if email.strip()
            ]

        from company.company.doctype.hrms_settings.hrms_settings import get_email_branding
        branding = get_email_branding()

        # Email HTML Template
        message = f"""
        <div style="font-family:'Poppins','Segoe UI',Arial,sans-serif;background:#e7f6ed;padding:40px;">
            <div style="max-width:600px;margin:auto;background:white;border-radius:14px;
                        box-shadow:0 4px 12px rgba(25,135,84,0.2);overflow:hidden;">
                {branding['brand_bar_html']}
                <div style="background:#198754;color:white;padding:20px 26px;font-size:18px;font-weight:600;">
                    📝 New Job Application Received
                </div>

                <div style="padding:26px;color:#333;font-size:14px;line-height:1.6;">
                    <p>Dear HR,</p>
                    <p>A new job application has been submitted. Below are the details:</p>

                    <table style="width:100%;border-collapse:collapse;font-size:13px;margin-top:18px;
                                   border-radius:8px;overflow:hidden;">

                        <tr style="background:#eaf9f0;">
                            <td style="padding:10px 12px;font-weight:600;width:160px;">Applicant Name</td>
                            <td style="padding:10px 12px;">{self.applicant_name or '-'}</td>
                        </tr>

                        <tr style="background:#f4fcf7;">
                            <td style="padding:10px 12px;font-weight:600;">Email</td>
                            <td style="padding:10px 12px;">{self.email_id or '-'}</td>
                        </tr>

                        <tr style="background:#eaf9f0;">
                            <td style="padding:10px 12px;font-weight:600;">Phone</td>
                            <td style="padding:10px 12px;">{self.phone_number or '-'}</td>
                        </tr>

                        <tr style="background:#f4fcf7%;">
                            <td style="padding:10px 12px;font-weight:600;">Job Opening</td>
                            <td style="padding:10px 12px;">{self.job_title or '-'}</td>
                        </tr>

                        <tr style="background:#eaf9f0;">
                            <td style="padding:10px 12px;font-weight:600;">Status</td>
                            <td style="padding:10px 12px;">{self.status or '-'}</td>
                        </tr>

                        <tr style="background:#f4fcf7;">
                            <td style="padding:10px 12px;font-weight:600;">Location</td>
                            <td style="padding:10px 12px;">
                                {self.city or '-'}, {self.state or '-'}, {self.country or '-'}
                            </td>
                        </tr>

                        <tr style="background:#eaf9f0;">
                            <td style="padding:10px 12px;font-weight:600;">Resume</td>
                            <td style="padding:10px 12px;">
                                <a href="{self.resume_attachment}" target="_blank">Download Resume</a>
                            </td>
                        </tr>

                    </table>

                    <div style="text-align:center;margin-top:28px;">
                        <a href="{frappe.utils.get_url('/app/job-applicant/' + self.name)}"
                           style="background:#198754;color:white;padding:12px 24px;text-decoration:none;
                                  border-radius:8px;font-size:14px;font-weight:500;">
                            View in ERP
                        </a>
                    </div>
                </div>

                <div style="background:#c9e9d4;padding:12px 20px;text-align:center;
                            font-size:12px;color:#0f5132;">
                    This is an automated message from {frappe.utils.escape_html(branding['company_name'])}.
                </div>
            </div>
        </div>
        """

        frappe.sendmail(
            recipients=recipients,
            cc=cc_list,
            subject=f"📝 New Job Application - {self.applicant_name}",
            message=message,
            reference_doctype=self.doctype,
            reference_name=self.name,
        )
