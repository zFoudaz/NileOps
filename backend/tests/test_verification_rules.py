from datetime import date
import io
from pathlib import Path

from PIL import Image, ImageDraw

from app.models.enums import DocumentType
from app.services.verification.forensics import run_image_forensics_check
from app.services.verification.rules import (
    evaluate_customer_identity,
    evaluate_dates_and_freshness,
    evaluate_math_and_policy,
    evaluate_visual_assessment,
    parse_numeric,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _sample_doc(rel_path: str) -> Path:
    candidates = [
        REPO_ROOT / "sample_documents" / rel_path,
        Path("/app/sample_documents") / rel_path,
    ]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(rel_path)


def test_forensics_passes_on_sample_documents(fake_s3_storage):
    income_key = fake_s3_storage.save_bytes(
        "sample",
        "proof_of_income.png",
        _sample_doc("card_issuance/credit/proof_of_income.png").read_bytes(),
        "image/png",
    )
    guar_key = fake_s3_storage.save_bytes(
        "sample",
        "guarantee_proof.png",
        _sample_doc("card_issuance/credit/guarantee_proof.png").read_bytes(),
        "image/png",
    )

    res_income = run_image_forensics_check(income_key)
    assert res_income["passed"] is True
    assert all(c["status"] == "pass" for c in res_income["checks"])

    res_guar = run_image_forensics_check(guar_key)
    assert res_guar["passed"] is True
    assert all(c["status"] == "pass" for c in res_guar["checks"])


def test_forensics_fails_on_tiny_blank_corrupt_and_photoshop_exif(fake_s3_storage):
    # 1. Missing / corrupt
    missing = run_image_forensics_check("missing/does_not_exist.png")
    assert missing["passed"] is False

    corrupt_key = fake_s3_storage.save_bytes("forensics-test", "corrupt.jpg", b"not an image", "image/jpeg")
    assert run_image_forensics_check(corrupt_key)["passed"] is False

    # 2. Tiny (< 300px)
    tiny_buf = io.BytesIO()
    img_tiny = Image.new("RGB", (120, 120), color=(255, 255, 255))
    ImageDraw.Draw(img_tiny).line([(0, 0), (120, 120)], fill=(0, 0, 0), width=3)
    img_tiny.save(tiny_buf, format="PNG")
    tiny_key = fake_s3_storage.save_bytes("forensics-test", "tiny.png", tiny_buf.getvalue(), "image/png")
    res_tiny = run_image_forensics_check(tiny_key)
    assert res_tiny["passed"] is False
    assert any(c["name"] == "image_resolution" and c["status"] == "fail" for c in res_tiny["checks"])

    # 3. Blank / flat image (low edge variance)
    blank_buf = io.BytesIO()
    Image.new("RGB", (500, 500), color=(240, 240, 240)).save(blank_buf, format="PNG")
    blank_key = fake_s3_storage.save_bytes("forensics-test", "blank.png", blank_buf.getvalue(), "image/png")
    res_blank = run_image_forensics_check(blank_key)
    assert res_blank["passed"] is False
    assert any(c["name"] == "image_sharpness" and c["status"] == "fail" for c in res_blank["checks"])

    # 4. Photoshop EXIF Software tag
    ps_buf = io.BytesIO()
    ps_img = Image.new("RGB", (500, 500), color=(255, 255, 255))
    draw = ImageDraw.Draw(ps_img)
    for x in range(20, 480, 40):
        draw.rectangle([x, 40, x + 20, 460], fill=(20, 40, 80))
    exif = ps_img.getexif()
    exif[305] = "Adobe Photoshop 25.0 (Windows)"
    ps_img.save(ps_buf, format="JPEG", exif=exif)
    ps_key = fake_s3_storage.save_bytes("forensics-test", "edited.jpg", ps_buf.getvalue(), "image/jpeg")

    res_ps = run_image_forensics_check(ps_key)
    assert res_ps["passed"] is False
    assert any(c["name"] == "metadata_tampering" and c["status"] == "fail" for c in res_ps["checks"])


def test_parse_numeric_handles_arabic_indic_and_currency():
    assert parse_numeric("٢٩٬٤٠٠ ج.م") == 29400.0
    assert parse_numeric("100,000 EGP") == 100000.0
    assert parse_numeric(25000) == 25000.0
    assert parse_numeric(True) is None
    assert parse_numeric("غير محدد") is None


def test_dates_and_freshness_across_all_subtypes():
    today = date(2026, 12, 15)

    # HR letter valid (20 days old) + credit tenure > 6 months
    ok_hr = evaluate_dates_and_freshness(
        DocumentType.PROOF_OF_INCOME,
        "hr_salary_letter",
        issue_date="2026-11-25",
        hire_date="2021-03-01",
        request_type="card_issuance",
        sub_type="credit",
        today=today,
    )
    assert ok_hr["passed"] is True
    assert ok_hr["warnings"] == []

    # HR letter stale (> 60 days)
    stale_hr = evaluate_dates_and_freshness(
        DocumentType.PROOF_OF_INCOME,
        "hr_salary_letter",
        issue_date="2026-09-01",
        today=today,
    )
    assert stale_hr["passed"] is False

    # Future issue date
    future_hr = evaluate_dates_and_freshness(
        DocumentType.PROOF_OF_INCOME,
        "payslip",
        issue_date="2026-12-25",
        today=today,
    )
    assert future_hr["passed"] is False

    # Short tenure warning on credit card (< 6 months)
    short_tenure = evaluate_dates_and_freshness(
        DocumentType.PROOF_OF_INCOME,
        "hr_salary_letter",
        issue_date="2026-12-01",
        hire_date="2026-10-01",
        request_type="card_issuance",
        sub_type="credit",
        today=today,
    )
    assert short_tenure["passed"] is True
    assert len(short_tenure["warnings"]) == 1

    # Tax card: old issue_date (4 years ago) + future expiry_date -> PASS
    ok_tax = evaluate_dates_and_freshness(
        DocumentType.PROOF_OF_INCOME,
        "tax_card",
        issue_date="2022-05-01",
        expiry_date="2027-05-01",
        today=today,
    )
    assert ok_tax["passed"] is True

    # Tax card expired -> FAIL
    exp_tax = evaluate_dates_and_freshness(
        DocumentType.PROOF_OF_INCOME,
        "tax_card",
        expiry_date="2026-01-01",
        today=today,
    )
    assert exp_tax["passed"] is False

    # Commercial register: recent issue_date (<= 90 days) -> PASS
    ok_cr = evaluate_dates_and_freshness(
        DocumentType.PROOF_OF_INCOME,
        "commercial_register",
        issue_date="2026-10-15",
        today=today,
    )
    assert ok_cr["passed"] is True

    # CD pledge: expired maturity_date -> FAIL; future -> PASS
    bad_cd = evaluate_dates_and_freshness(
        DocumentType.GUARANTEE_PROOF,
        "cd_pledge",
        issue_date="2026-12-01",
        maturity_date="2026-11-01",
        today=today,
    )
    assert bad_cd["passed"] is False

    # Salary transfer undertaking: skips maturity_date
    ok_transfer = evaluate_dates_and_freshness(
        DocumentType.GUARANTEE_PROOF,
        "salary_transfer_undertaking",
        issue_date="2026-12-01",
        today=today,
    )
    assert ok_transfer["passed"] is True
    assert any(c["name"] == "guarantee_maturity" and c["status"] == "skipped" for c in ok_transfer["checks"])


def test_math_and_policy_across_subtypes():
    # Valid HR salary breakdown + matching written amount
    ok_hr = evaluate_math_and_policy(
        DocumentType.PROOF_OF_INCOME,
        "hr_salary_letter",
        basic_salary="25,000 ج.م",
        allowances="10,000 ج.م",
        gross_salary="35,000 ج.م",
        deductions="5,600 ج.م",
        net_salary="29,400 ج.م",
        written_net_amount_numeric=29400,
    )
    assert ok_hr["passed"] is True

    # Tampered net salary vs gross - deductions & written mismatch
    bad_hr = evaluate_math_and_policy(
        DocumentType.PROOF_OF_INCOME,
        "hr_salary_letter",
        basic_salary=25000,
        allowances=10000,
        gross_salary=35000,
        deductions=5600,
        net_salary=49400,
        written_net_amount_numeric=29400,
    )
    assert bad_hr["passed"] is False
    failed_names = {c["name"] for c in bad_hr["checks"] if c["status"] == "fail"}
    assert "net_salary_arithmetic" in failed_names
    assert "written_amount_parity" in failed_names

    # Bank statement positive deposit -> PASS
    ok_stmt = evaluate_math_and_policy(
        DocumentType.PROOF_OF_INCOME,
        "bank_statement",
        average_monthly_salary_deposit=18500,
    )
    assert ok_stmt["passed"] is True

    # Tax card / commercial register skip math -> PASS
    ok_tax = evaluate_math_and_policy(DocumentType.PROOF_OF_INCOME, "tax_card")
    assert ok_tax["passed"] is True
    assert ok_tax["checks"][0]["status"] == "skipped"

    # CD pledge below 5,556 EGP floor -> FAIL; 100,000 -> PASS
    low_cd = evaluate_math_and_policy(
        DocumentType.GUARANTEE_PROOF,
        "cd_pledge",
        guarantee_amount=4000,
    )
    assert low_cd["passed"] is False

    ok_cd = evaluate_math_and_policy(
        DocumentType.GUARANTEE_PROOF,
        "cd_pledge",
        guarantee_amount="100,000 ج.م",
    )
    assert ok_cd["passed"] is True

    # Salary transfer undertaking skips CD 5,556 floor -> PASS even at 4,500 EGP salary
    ok_sal_guar = evaluate_math_and_policy(
        DocumentType.GUARANTEE_PROOF,
        "salary_transfer_undertaking",
        net_salary=4500,
    )
    assert ok_sal_guar["passed"] is True


def test_identity_cross_check_nid_flexible_fallback_and_warnings():
    # 1. Exact NID + normalized Arabic name match
    ok = evaluate_customer_identity(
        doc_holder_name="محمد محمد أحمد حسنين",
        doc_national_id="٢٩٨١٠١٥٠١٠١٢٣٥",
        doc_job_title="مهندس برمجيات أول",
        doc_employer_name="شركة النيل",
        reference_name="محمد محمد احمد حسنين",
        reference_national_id="29810150101235",
        reference_job="مهندس برمجيات",
    )
    assert ok["passed"] is True
    assert ok["warnings"] == []

    # 2. Printed NID mismatch -> HARD FAIL
    bad_nid = evaluate_customer_identity(
        doc_holder_name="محمد محمد أحمد حسنين",
        doc_national_id="29901010109999",
        doc_job_title=None,
        doc_employer_name=None,
        reference_name="محمد محمد أحمد حسنين",
        reference_national_id="29810150101235",
    )
    assert bad_nid["passed"] is False

    # 3. Omitted NID + matching name -> PASS with soft warning
    no_nid = evaluate_customer_identity(
        doc_holder_name="محمد محمد احمد حسنين",
        doc_national_id=None,
        doc_job_title="محاسب",
        doc_employer_name=None,
        reference_name="محمد محمد أحمد حسنين",
        reference_national_id="29810150101235",
        reference_job="مهندس برمجيات",
    )
    assert no_nid["passed"] is True
    assert len(no_nid["warnings"]) == 2  # omitted NID + job title mismatch soft warnings

    # 4. Different name -> HARD FAIL
    bad_name = evaluate_customer_identity(
        doc_holder_name="خالد محمود إبراهيم علي",
        doc_national_id=None,
        doc_job_title=None,
        doc_employer_name=None,
        reference_name="محمد محمد أحمد حسنين",
        reference_national_id="29810150101235",
    )
    assert bad_name["passed"] is False


def test_visual_assessment_enforcement():
    # Missing stamp on HR letter -> FAIL
    res = evaluate_visual_assessment(
        DocumentType.PROOF_OF_INCOME,
        {
            "is_expected_document_type": True,
            "detected_subtype": "hr_salary_letter",
            "has_letterhead": True,
            "has_official_stamp": False,
            "has_signature": True,
            "is_legible": True,
            "is_complete_frame": True,
            "tampering_suspected": False,
        },
    )
    assert res["passed"] is False
    assert any(c["name"] == "official_stamp" and c["status"] == "fail" for c in res["checks"])

    # Digital bank statement without handwritten signature/stamp -> PASS
    stmt = evaluate_visual_assessment(
        DocumentType.PROOF_OF_INCOME,
        {
            "is_expected_document_type": True,
            "detected_subtype": "bank_statement",
            "has_letterhead": True,
            "has_official_stamp": False,
            "has_signature": False,
            "is_legible": True,
            "is_complete_frame": True,
            "tampering_suspected": False,
        },
    )
    assert stmt["passed"] is True
