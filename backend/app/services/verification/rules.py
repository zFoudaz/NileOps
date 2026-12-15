from datetime import date, timedelta
import re
from typing import Any, Optional

from app.models.enums import DocumentType
from app.services.validation.helpers import normalize_arabic, normalize_digits, parse_date

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_HONORIFIC_TOKENS = {
    "السيد",
    "السيده",
    "الاستاذ",
    "الاستاذه",
    "استاذ",
    "استاذه",
    "دكتور",
    "دكتوره",
    "مهندس",
    "مهندسه",
    "mr",
    "mrs",
    "ms",
    "dr",
    "eng",
}

MIN_CD_GUARANTEE_EGP = 5556.0  # 90% LTV >= 5,000 EGP minimum credit limit (fees_and_limits.md)


def _doc_type_str(document_type: DocumentType | str) -> str:
    return (
        document_type.value.lower()
        if hasattr(document_type, "value")
        else str(document_type).strip().lower()
    )


def _subtype_str(subtype: Optional[str]) -> str:
    return (subtype or "unknown").strip().lower() or "unknown"


def _make_check(
    layer: str,
    name: str,
    status: str,
    reason: str,
    evidence: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "layer": layer,
        "name": name,
        "status": status,
        "reason": reason,
        "evidence": evidence or {},
    }


def parse_numeric(value: Any) -> Optional[float]:
    """Parse an Arabic-Indic or ASCII numeric amount (stripping commas and currency labels)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = normalize_digits(str(value))
    if not text:
        return None
    cleaned = text.replace(",", "").replace("٬", "").replace(" ", "")
    match = _NUMBER_RE.search(cleaned)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _tokenize_person_name(name: str) -> list[str]:
    norm = normalize_arabic(name)
    tokens = [
        tok.strip(".,:;/-()[]")
        for tok in norm.split()
        if tok.strip(".,:;/-()[]")
    ]
    return [tok for tok in tokens if tok and tok not in _HONORIFIC_TOKENS]


def _names_match(doc_name: str, ref_name: str) -> tuple[bool, dict[str, Any]]:
    doc_tokens = _tokenize_person_name(doc_name)
    ref_tokens = _tokenize_person_name(ref_name)
    evidence = {"doc_tokens": doc_tokens, "ref_tokens": ref_tokens}
    if not doc_tokens or not ref_tokens:
        return False, evidence

    if doc_tokens == ref_tokens:
        return True, {**evidence, "match_type": "exact_normalized"}

    shorter, longer = (
        (doc_tokens, ref_tokens) if len(doc_tokens) <= len(ref_tokens) else (ref_tokens, doc_tokens)
    )
    if len(shorter) >= 2:
        # Ordered subsequence check (handles 3-part vs 4-part name or omitted middle/grandfather segment)
        idx = 0
        for tok in longer:
            if idx < len(shorter) and tok == shorter[idx]:
                idx += 1
        if idx == len(shorter) and shorter[0] == longer[0]:
            return True, {**evidence, "match_type": "ordered_subsequence"}

    overlap = len(set(doc_tokens) & set(ref_tokens))
    ratio = overlap / max(len(doc_tokens), len(ref_tokens))
    if len(doc_tokens) >= 2 and len(ref_tokens) >= 2 and doc_tokens[0] == ref_tokens[0] and ratio >= 0.75:
        return True, {**evidence, "match_type": "high_overlap", "ratio": round(ratio, 2)}

    return False, {**evidence, "match_type": "mismatch", "ratio": round(ratio, 2)}


def evaluate_visual_assessment(
    document_type: DocumentType | str,
    visual_assessment: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministically enforce visual authenticity & formal elements per subtype."""
    dtype = _doc_type_str(document_type)
    va = visual_assessment if isinstance(visual_assessment, dict) else {}
    if not va:
        return {
            "passed": False,
            "checks": [
                _make_check(
                    "visual",
                    "visual_inspection",
                    "fail",
                    "لم يتم الحصول على تقييم بصري منظم للمستند من نموذج الفحص",
                )
            ],
            "warnings": [],
        }

    checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    subtype = _subtype_str(va.get("detected_subtype"))

    is_expected = va.get("is_expected_document_type")
    if is_expected is False or subtype == "unknown":
        checks.append(
            _make_check(
                "visual",
                "document_type_match",
                "fail",
                f"المستند المرفوع لا يطابق نوع المستند المطلوب ({dtype})",
                {"detected_subtype": subtype, "visual_notes": va.get("visual_notes")},
            )
        )
    else:
        checks.append(
            _make_check(
                "visual",
                "document_type_match",
                "pass",
                f"نوع المستند مطابق ومصنف كـ ({subtype})",
                {"detected_subtype": subtype},
            )
        )

    if va.get("is_legible") is False:
        checks.append(
            _make_check(
                "visual",
                "visual_legibility",
                "fail",
                "النصوص أو الأرقام في المستند غير مقروءة بوضوح",
                {"visual_notes": va.get("visual_notes")},
            )
        )
    else:
        checks.append(_make_check("visual", "visual_legibility", "pass", "بيانات المستند مقروءة بصرياً"))

    if va.get("tampering_suspected") is True:
        cues = va.get("tampering_cues") or va.get("visual_notes") or "مؤشرات تلاعب بصري"
        checks.append(
            _make_check(
                "visual",
                "visual_tampering",
                "fail",
                f"اشتباه في وجود تعديل أو تلاعب بصري بالمستند: {cues}",
                {"tampering_cues": va.get("tampering_cues")},
            )
        )
    else:
        checks.append(_make_check("visual", "visual_tampering", "pass", "لا توجد مؤشرات تلاعب بصري ظاهرة"))

    if va.get("is_complete_frame") is False:
        warn_msg = "إطار المستند مقصوص جزئياً — يرجى التأكد من اكتمال الورقة الأصلية"
        warnings.append(warn_msg)
        checks.append(_make_check("visual", "frame_completeness", "warn", warn_msg))

    # Formal elements by subtype
    requires_letterhead = subtype in {
        "hr_salary_letter",
        "payslip",
        "bank_statement",
        "commercial_register",
        "tax_card",
        "pension_statement",
        "cd_pledge",
        "salary_transfer_undertaking",
        "bank_guarantee",
    }
    requires_stamp = subtype in {
        "hr_salary_letter",
        "payslip",
        "commercial_register",
        "tax_card",
        "pension_statement",
        "cd_pledge",
        "salary_transfer_undertaking",
        "bank_guarantee",
    }
    requires_signature = subtype in {
        "hr_salary_letter",
        "payslip",
        "cd_pledge",
        "salary_transfer_undertaking",
        "bank_guarantee",
    }
    requires_undertaking = dtype == DocumentType.GUARANTEE_PROOF.value and subtype in {
        "cd_pledge",
        "salary_transfer_undertaking",
        "bank_guarantee",
    }

    if requires_letterhead and va.get("has_letterhead") is False:
        checks.append(
            _make_check("visual", "official_letterhead", "fail", "المستند يفتقر إلى ترويسة جهة الإصدار الرسمية")
        )
    elif requires_letterhead:
        checks.append(_make_check("visual", "official_letterhead", "pass", "تتوفر ترويسة جهة الإصدار"))

    if requires_stamp and va.get("has_official_stamp") is False:
        checks.append(
            _make_check("visual", "official_stamp", "fail", "المستند غير مختوم بختم رسمي معتمد")
        )
    elif requires_stamp:
        checks.append(_make_check("visual", "official_stamp", "pass", "يتوفر ختم رسمي على المستند"))

    if requires_signature and va.get("has_signature") is False:
        checks.append(
            _make_check("visual", "authorized_signature", "fail", "المستند يفتقر إلى توقيع المسؤول المختص")
        )
    elif requires_signature:
        checks.append(_make_check("visual", "authorized_signature", "pass", "يتوفر توقيع المسؤول المختص"))

    if requires_undertaking and va.get("has_required_undertaking_clause") is False:
        checks.append(
            _make_check(
                "visual",
                "undertaking_clause",
                "fail",
                "مستند الضمان لا يحتوي على نص صريح للتحفظ أو الالتزام بالضمان",
            )
        )
    elif requires_undertaking:
        checks.append(
            _make_check("visual", "undertaking_clause", "pass", "يتوفر نص الإقرار/الالتزام بالضمان")
        )

    passed = all(c["status"] != "fail" for c in checks)
    return {"passed": passed, "checks": checks, "warnings": warnings}


def evaluate_dates_and_freshness(
    document_type: DocumentType | str,
    document_subtype: Optional[str],
    issue_date: Any = None,
    expiry_date: Any = None,
    maturity_date: Any = None,
    hire_date: Any = None,
    request_type: Optional[str] = None,
    sub_type: Optional[str] = None,
    today: Optional[date] = None,
) -> dict[str, Any]:
    """Deterministically validate issue recency, expiry/maturity dates, and employment tenure."""
    ref_today = today or date.today()
    subtype = _subtype_str(document_subtype)
    dtype = _doc_type_str(document_type)
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []

    if subtype == "unknown":
        checks.append(
            _make_check("dates", "subtype_dates", "fail", "تعذر التحقق من التواريخ لعدم وضوح نوع المستند")
        )
        return {"passed": False, "checks": checks, "warnings": warnings}

    parsed_issue = parse_date(issue_date)
    parsed_expiry = parse_date(expiry_date)
    parsed_maturity = parse_date(maturity_date)
    parsed_hire = parse_date(hire_date)

    # 1. Non-future issue_date check when provided
    if parsed_issue and parsed_issue > ref_today + timedelta(days=1):
        checks.append(
            _make_check(
                "dates",
                "issue_date_recency",
                "fail",
                f"تاريخ إصدار المستند ({parsed_issue.isoformat()}) في المستقبل",
                {"issue_date": parsed_issue.isoformat(), "today": ref_today.isoformat()},
            )
        )
    elif subtype == "tax_card":
        # Tax cards are valid for 5 years and validated by expiry_date > today
        if issue_date and not parsed_issue:
            checks.append(
                _make_check("dates", "issue_date_recency", "warn", f"تعذر تحليل تاريخ الإصدار: {issue_date}")
            )
        else:
            checks.append(
                _make_check(
                    "dates",
                    "issue_date_recency",
                    "skipped",
                    "البطاقة الضريبية تُراجع بتاريخ الانتهاء بدلاً من شرط الإصدار الحديث",
                )
            )
        if not parsed_expiry:
            checks.append(
                _make_check(
                    "dates",
                    "tax_card_expiry",
                    "fail",
                    "تاريخ انتهاء البطاقة الضريبية مفقود أو غير صالح",
                    {"raw_expiry_date": expiry_date},
                )
            )
        elif parsed_expiry <= ref_today:
            checks.append(
                _make_check(
                    "dates",
                    "tax_card_expiry",
                    "fail",
                    f"البطاقة الضريبية منتهية الصلاحية ({parsed_expiry.isoformat()})",
                    {"expiry_date": parsed_expiry.isoformat(), "today": ref_today.isoformat()},
                )
            )
        else:
            checks.append(
                _make_check(
                    "dates",
                    "tax_card_expiry",
                    "pass",
                    "البطاقة الضريبية سارية المفعول",
                    {"expiry_date": parsed_expiry.isoformat()},
                )
            )
    elif subtype == "commercial_register":
        if parsed_expiry is not None:
            if parsed_expiry <= ref_today:
                checks.append(
                    _make_check(
                        "dates",
                        "commercial_register_validity",
                        "fail",
                        f"السجل التجاري منتهي الصلاحية ({parsed_expiry.isoformat()})",
                        {"expiry_date": parsed_expiry.isoformat(), "today": ref_today.isoformat()},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "dates",
                        "commercial_register_validity",
                        "pass",
                        "السجل التجاري ساري المفعول",
                        {"expiry_date": parsed_expiry.isoformat()},
                    )
                )
        elif parsed_issue is None:
            checks.append(
                _make_check(
                    "dates",
                    "commercial_register_validity",
                    "fail",
                    "مفقود تاريخ إصدار مستخرج السجل التجاري أو تاريخ انتهائه",
                )
            )
        else:
            age_days = (ref_today - parsed_issue).days
            if age_days > 90:
                checks.append(
                    _make_check(
                        "dates",
                        "commercial_register_validity",
                        "fail",
                        f"مستخرج السجل التجاري قديم ({age_days} يوماً، الحد الأقصى 90 يوماً)",
                        {"issue_date": parsed_issue.isoformat(), "age_days": age_days},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "dates",
                        "commercial_register_validity",
                        "pass",
                        "مستخرج السجل التجاري حديث",
                        {"issue_date": parsed_issue.isoformat(), "age_days": age_days},
                    )
                )
    else:
        max_age_days = 90 if subtype in {"bank_statement", "pension_statement"} else 60
        if parsed_issue is None:
            checks.append(
                _make_check(
                    "dates",
                    "issue_date_recency",
                    "fail",
                    "تاريخ إصدار المستند مفقود أو بصيغة غير واضحة",
                    {"raw_issue_date": issue_date},
                )
            )
        else:
            age_days = (ref_today - parsed_issue).days
            if age_days > max_age_days:
                checks.append(
                    _make_check(
                        "dates",
                        "issue_date_recency",
                        "fail",
                        f"المستند قديم؛ مر على إصداره {age_days} يوماً (الحد الأقصى {max_age_days} يوماً)",
                        {
                            "issue_date": parsed_issue.isoformat(),
                            "age_days": age_days,
                            "max_age_days": max_age_days,
                        },
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "dates",
                        "issue_date_recency",
                        "pass",
                        f"تاريخ الإصدار حديث ({parsed_issue.isoformat()})",
                        {"issue_date": parsed_issue.isoformat(), "age_days": age_days},
                    )
                )

    # 2. Employment tenure check for HR letters / payslips
    if subtype in {"hr_salary_letter", "payslip"} and hire_date:
        if parsed_hire is None:
            warn_msg = f"تعذر قراءة تاريخ التعيين ({hire_date})"
            warnings.append(warn_msg)
            checks.append(_make_check("dates", "employment_tenure", "warn", warn_msg))
        elif parsed_hire > ref_today + timedelta(days=1) or (parsed_issue and parsed_hire > parsed_issue):
            checks.append(
                _make_check(
                    "dates",
                    "employment_tenure",
                    "fail",
                    f"تاريخ التعيين ({parsed_hire.isoformat()}) غير منطقي مقارنة بتاريخ الإصدار/اليوم",
                    {"hire_date": parsed_hire.isoformat()},
                )
            )
        else:
            tenure_days = (ref_today - parsed_hire).days
            if (request_type or "").lower() == "card_issuance" and (sub_type or "").lower() == "credit" and tenure_days < 180:
                warn_msg = f"مدة الخدمة الحالية ({tenure_days} يوماً) أقل من 6 أشهر لطلب البطاقة الائتمانية"
                warnings.append(warn_msg)
                checks.append(
                    _make_check(
                        "dates",
                        "employment_tenure",
                        "warn",
                        warn_msg,
                        {"hire_date": parsed_hire.isoformat(), "tenure_days": tenure_days},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "dates",
                        "employment_tenure",
                        "pass",
                        "تاريخ التعيين والاستقرار الوظيفي سليم",
                        {"hire_date": parsed_hire.isoformat(), "tenure_days": tenure_days},
                    )
                )

    # 3. Maturity / expiry check for guarantee documents
    if dtype == DocumentType.GUARANTEE_PROOF.value:
        if subtype == "salary_transfer_undertaking":
            checks.append(
                _make_check(
                    "dates",
                    "guarantee_maturity",
                    "skipped",
                    "تعهد تحويل الراتب لا يتطلب تاريخ استحقاق شهادة/وديعة",
                )
            )
        elif subtype in {"cd_pledge", "bank_guarantee"}:
            target_date = parsed_maturity or parsed_expiry
            if target_date is None:
                checks.append(
                    _make_check(
                        "dates",
                        "guarantee_maturity",
                        "fail",
                        "تاريخ استحقاق/انتهاء الضمان مفقود أو غير صالح",
                        {"raw_maturity_date": maturity_date, "raw_expiry_date": expiry_date},
                    )
                )
            elif target_date <= ref_today:
                checks.append(
                    _make_check(
                        "dates",
                        "guarantee_maturity",
                        "fail",
                        f"شهادة/خطاب الضمان منتهي الصلاحية في ({target_date.isoformat()})",
                        {"maturity_date": target_date.isoformat(), "today": ref_today.isoformat()},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "dates",
                        "guarantee_maturity",
                        "pass",
                        f"تاريخ استحقاق الضمان سارٍ حتى ({target_date.isoformat()})",
                        {"maturity_date": target_date.isoformat()},
                    )
                )

    passed = all(c["status"] != "fail" for c in checks)
    return {"passed": passed, "checks": checks, "warnings": warnings}


def evaluate_math_and_policy(
    document_type: DocumentType | str,
    document_subtype: Optional[str],
    basic_salary: Any = None,
    allowances: Any = None,
    gross_salary: Any = None,
    deductions: Any = None,
    net_salary: Any = None,
    written_net_amount_numeric: Any = None,
    average_monthly_salary_deposit: Any = None,
    guarantee_amount: Any = None,
) -> dict[str, Any]:
    """Deterministically validate salary arithmetic, written-amount parity, and collateral thresholds."""
    dtype = _doc_type_str(document_type)
    subtype = _subtype_str(document_subtype)
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []

    if subtype == "unknown":
        checks.append(
            _make_check("math_policy", "policy_check", "fail", "تعذر التحقق الحسابي لعدم وضوح نوع المستند")
        )
        return {"passed": False, "checks": checks, "warnings": warnings}

    if dtype == DocumentType.PROOF_OF_INCOME.value:
        if subtype in {"commercial_register", "tax_card"}:
            checks.append(
                _make_check(
                    "math_policy",
                    "income_math",
                    "skipped",
                    "السجل التجاري والبطاقة الضريبية لا يتضمنان جدول مفردات مرتب",
                )
            )
            return {"passed": True, "checks": checks, "warnings": warnings}

        if subtype == "bank_statement":
            avg_deposit = parse_numeric(average_monthly_salary_deposit)
            if avg_deposit is None:
                avg_deposit = parse_numeric(net_salary)
            if avg_deposit is None or avg_deposit <= 0:
                checks.append(
                    _make_check(
                        "math_policy",
                        "bank_statement_salary_deposit",
                        "fail",
                        "لم يتم رصد متوسط إيداعات راتب شهري موجب في كشف الحساب البنكي",
                        {"average_monthly_salary_deposit": average_monthly_salary_deposit},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "math_policy",
                        "bank_statement_salary_deposit",
                        "pass",
                        f"متوسط إيداعات الدخل الشهري موجب ({avg_deposit:,.2f} ج.م)",
                        {"average_monthly_salary_deposit": avg_deposit},
                    )
                )
            return {"passed": all(c["status"] != "fail" for c in checks), "checks": checks, "warnings": warnings}

        if subtype == "pension_statement":
            net_val = parse_numeric(net_salary)
            if net_val is None or net_val <= 0:
                checks.append(
                    _make_check(
                        "math_policy",
                        "pension_amount",
                        "fail",
                        "قيمة المعاش الشهري غير واضحة أو غير موجبة",
                        {"net_salary": net_salary},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "math_policy",
                        "pension_amount",
                        "pass",
                        f"قيمة المعاش الشهري موجبة ({net_val:,.2f} ج.م)",
                        {"net_salary": net_val},
                    )
                )
            return {"passed": all(c["status"] != "fail" for c in checks), "checks": checks, "warnings": warnings}

        # HR salary letter / payslip
        basic_val = parse_numeric(basic_salary)
        allow_val = parse_numeric(allowances)
        gross_val = parse_numeric(gross_salary)
        ded_val = parse_numeric(deductions)
        net_val = parse_numeric(net_salary)
        written_val = parse_numeric(written_net_amount_numeric)

        if net_val is None or net_val <= 0:
            checks.append(
                _make_check(
                    "math_policy",
                    "net_salary_positive",
                    "fail",
                    "صافي الدخل الشهري مفقود أو غير موجب",
                    {"net_salary": net_salary},
                )
            )
        else:
            checks.append(
                _make_check(
                    "math_policy",
                    "net_salary_positive",
                    "pass",
                    f"صافي الراتب الشهري موجب ({net_val:,.2f} ج.م)",
                    {"net_salary": net_val},
                )
            )

        if basic_val is not None and allow_val is not None and gross_val is not None:
            expected_gross = basic_val + allow_val
            tol = max(1.0, 0.01 * abs(gross_val))
            if abs(expected_gross - gross_val) > tol:
                checks.append(
                    _make_check(
                        "math_policy",
                        "gross_salary_arithmetic",
                        "fail",
                        f"إجمالي الدخل ({gross_val:,.2f}) لا يساوي مجموع الأساسي والبدلات ({expected_gross:,.2f})",
                        {"basic": basic_val, "allowances": allow_val, "gross": gross_val},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "math_policy",
                        "gross_salary_arithmetic",
                        "pass",
                        "مجموع الراتب الأساسي والبدلات يطابق إجمالي الدخل",
                        {"basic": basic_val, "allowances": allow_val, "gross": gross_val},
                    )
                )
        else:
            checks.append(
                _make_check(
                    "math_policy",
                    "gross_salary_arithmetic",
                    "skipped",
                    "تفصيل الأساسي والبدلات غير مكتمل للتحقق الحسابي",
                )
            )

        if gross_val is not None and ded_val is not None and net_val is not None:
            expected_net = gross_val - ded_val
            tol = max(1.0, 0.01 * abs(gross_val))
            if abs(expected_net - net_val) > tol:
                checks.append(
                    _make_check(
                        "math_policy",
                        "net_salary_arithmetic",
                        "fail",
                        f"صافي الراتب ({net_val:,.2f}) لا يطابق الإجمالي مطروحاً منه الاستقطاعات ({expected_net:,.2f})",
                        {"gross": gross_val, "deductions": ded_val, "net": net_val},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "math_policy",
                        "net_salary_arithmetic",
                        "pass",
                        "صافي الراتب يطابق الإجمالي مطروحاً منه الاستقطاعات",
                        {"gross": gross_val, "deductions": ded_val, "net": net_val},
                    )
                )
        else:
            checks.append(
                _make_check(
                    "math_policy",
                    "net_salary_arithmetic",
                    "skipped",
                    "بيانات الإجمالي والاستقطاعات غير مكتملة للتحقق الحسابي",
                )
            )

        if written_val is not None and net_val is not None:
            if abs(written_val - net_val) > 1.0:
                checks.append(
                    _make_check(
                        "math_policy",
                        "written_amount_parity",
                        "fail",
                        f"التفقيط الكتابي للراتب ({written_val:,.2f}) يختلف عن القيمة الرقمية ({net_val:,.2f})",
                        {"written": written_val, "numeric": net_val},
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "math_policy",
                        "written_amount_parity",
                        "pass",
                        "التفقيط الكتابي يطابق صافي الراتب الرقمي",
                        {"written": written_val, "numeric": net_val},
                    )
                )

        return {"passed": all(c["status"] != "fail" for c in checks), "checks": checks, "warnings": warnings}

    # Guarantee proof math & policy
    if subtype == "salary_transfer_undertaking":
        sal_val = parse_numeric(net_salary)
        if sal_val is None:
            sal_val = parse_numeric(guarantee_amount)
        if sal_val is None or sal_val <= 0:
            checks.append(
                _make_check(
                    "math_policy",
                    "salary_transfer_amount",
                    "fail",
                    "قيمة الراتب المحوّل في تعهد جهة العمل غير واضحة أو غير موجبة",
                    {"net_salary": net_salary, "guarantee_amount": guarantee_amount},
                )
            )
        else:
            checks.append(
                _make_check(
                    "math_policy",
                    "salary_transfer_amount",
                    "pass",
                    f"قيمة الراتب المتعهد بتحويله موجبة ({sal_val:,.2f} ج.م)",
                    {"amount": sal_val},
                )
            )
        checks.append(
            _make_check(
                "math_policy",
                "collateral_ltv_threshold",
                "skipped",
                "تعهد تحويل الراتب لا يخضع للحد الأدنى لأصل الشهادة/الوديعة",
            )
        )
        return {"passed": all(c["status"] != "fail" for c in checks), "checks": checks, "warnings": warnings}

    # cd_pledge / bank_guarantee
    guar_val = parse_numeric(guarantee_amount)
    if guar_val is None or guar_val <= 0:
        checks.append(
            _make_check(
                "math_policy",
                "guarantee_amount_positive",
                "fail",
                "قيمة الضمان المالي مفقودة أو غير موجبة",
                {"guarantee_amount": guarantee_amount},
            )
        )
    else:
        checks.append(
            _make_check(
                "math_policy",
                "guarantee_amount_positive",
                "pass",
                f"قيمة الضمان المالي موجبة ({guar_val:,.2f} ج.م)",
                {"guarantee_amount": guar_val},
            )
        )
        indicative_limit = round(guar_val * 0.9, 2)
        if guar_val < MIN_CD_GUARANTEE_EGP:
            checks.append(
                _make_check(
                    "math_policy",
                    "collateral_ltv_threshold",
                    "fail",
                    f"قيمة الضمان ({guar_val:,.2f} ج.م) أقل من الحد اللازم لتغطية الحد الائتماني الأدنى 5,000 ج.م (90% = {indicative_limit:,.2f} ج.م)",
                    {"guarantee_amount": guar_val, "indicative_90pct_limit": indicative_limit},
                )
            )
        else:
            checks.append(
                _make_check(
                    "math_policy",
                    "collateral_ltv_threshold",
                    "pass",
                    f"قيمة الضمان تغطي الحد الائتماني الأدنى (الحد الاسترشادي 90% = {indicative_limit:,.2f} ج.م)",
                    {"guarantee_amount": guar_val, "indicative_90pct_limit": indicative_limit},
                )
            )

    return {"passed": all(c["status"] != "fail" for c in checks), "checks": checks, "warnings": warnings}


def evaluate_customer_identity(
    doc_holder_name: Optional[str],
    doc_national_id: Optional[str],
    doc_job_title: Optional[str],
    doc_employer_name: Optional[str],
    reference_name: Optional[str],
    reference_national_id: Optional[str],
    reference_job: Optional[str] = None,
    account_national_id: Optional[str] = None,
    income_employer_name: Optional[str] = None,
    document_subtype: Optional[str] = None,
) -> dict[str, Any]:
    """Cross-check document holder NID, Arabic full name, and job/employer consistency."""
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []

    clean_doc_nid = normalize_digits(str(doc_national_id)) if doc_national_id else ""
    clean_doc_nid = re.sub(r"\D", "", clean_doc_nid) if clean_doc_nid else ""
    clean_ref_nid = normalize_digits(str(reference_national_id)) if reference_national_id else ""
    clean_ref_nid = re.sub(r"\D", "", clean_ref_nid) if clean_ref_nid else ""
    clean_acc_nid = normalize_digits(str(account_national_id)) if account_national_id else ""
    clean_acc_nid = re.sub(r"\D", "", clean_acc_nid) if clean_acc_nid else ""

    # 1. National ID cross-check with flexible fallback if omitted
    if clean_doc_nid:
        expected_nid = clean_ref_nid or clean_acc_nid
        if not expected_nid:
            warn_msg = "تعذر التحقق من الرقم القومي لعدم توفره في بطاقة العميل"
            warnings.append(warn_msg)
            checks.append(_make_check("cross_doc", "national_id_match", "warn", warn_msg))
        elif clean_doc_nid != expected_nid or (clean_acc_nid and clean_doc_nid != clean_acc_nid):
            checks.append(
                _make_check(
                    "cross_doc",
                    "national_id_match",
                    "fail",
                    f"الرقم القومي بالمستند ({clean_doc_nid}) لا يطابق الرقم القومي المسجل للعميل ({expected_nid})",
                    {"doc_national_id": clean_doc_nid, "expected_national_id": expected_nid},
                )
            )
        else:
            checks.append(
                _make_check(
                    "cross_doc",
                    "national_id_match",
                    "pass",
                    "الرقم القومي بالمستند يطابق بطاقة العميل تماماً",
                    {"national_id": clean_doc_nid},
                )
            )
    else:
        warn_msg = "المستند لا يتضمن الرقم القومي؛ تم الاعتماد على مطابقة الاسم الكامل فقط ويُرجى التحقق الإضافي"
        warnings.append(warn_msg)
        checks.append(_make_check("cross_doc", "national_id_match", "warn", warn_msg))

    # 2. Arabic full name cross-check
    if not doc_holder_name or not str(doc_holder_name).strip():
        checks.append(
            _make_check("cross_doc", "holder_name_match", "fail", "اسم صاحب المستند غير موجود أو غير مقروء")
        )
    elif not reference_name or not str(reference_name).strip():
        warn_msg = "اسم العميل غير متوفر في بطاقة الرقم القومي للمطابقة"
        warnings.append(warn_msg)
        checks.append(_make_check("cross_doc", "holder_name_match", "warn", warn_msg))
    else:
        matched, evidence = _names_match(str(doc_holder_name), str(reference_name))
        if matched:
            checks.append(
                _make_check(
                    "cross_doc",
                    "holder_name_match",
                    "pass",
                    "اسم صاحب المستند يطابق اسم العميل في بطاقة الرقم القومي",
                    evidence,
                )
            )
        else:
            checks.append(
                _make_check(
                    "cross_doc",
                    "holder_name_match",
                    "fail",
                    f"الاسم بالمستند ({doc_holder_name}) لا يطابق الاسم في بطاقة الرقم القومي ({reference_name})",
                    evidence,
                )
            )

    # 3. Soft job title warning vs national_id_back.job
    if doc_job_title and reference_job:
        norm_doc_job = normalize_arabic(doc_job_title)
        norm_ref_job = normalize_arabic(reference_job)
        doc_words = {w for w in norm_doc_job.split() if len(w) >= 2}
        ref_words = {w for w in norm_ref_job.split() if len(w) >= 2}
        if norm_doc_job and norm_ref_job and not (doc_words & ref_words):
            warn_msg = (
                f"المسمى الوظيفي بالمستند ({doc_job_title}) يختلف عن المهنة المدونة بظهر البطاقة ({reference_job})"
            )
            warnings.append(warn_msg)
            checks.append(_make_check("cross_doc", "job_title_consistency", "warn", warn_msg))
        else:
            checks.append(
                _make_check("cross_doc", "job_title_consistency", "pass", "المسمى الوظيفي متسق مع بيانات البطاقة")
            )

    # 4. Salary transfer undertaking employer consistency vs proof_of_income
    if _subtype_str(document_subtype) == "salary_transfer_undertaking" and income_employer_name and doc_employer_name:
        norm_inc = normalize_arabic(income_employer_name)
        norm_doc = normalize_arabic(doc_employer_name)
        inc_words = {w for w in norm_inc.split() if len(w) >= 2}
        doc_words = {w for w in norm_doc.split() if len(w) >= 2}
        if inc_words and doc_words and not (inc_words & doc_words):
            warn_msg = (
                f"جهة العمل في تعهد تحويل الراتب ({doc_employer_name}) تختلف عن جهة العمل في إثبات الدخل ({income_employer_name})"
            )
            warnings.append(warn_msg)
            checks.append(_make_check("cross_doc", "employer_consistency", "warn", warn_msg))
        else:
            checks.append(
                _make_check("cross_doc", "employer_consistency", "pass", "جهة العمل متطابقة مع مستند إثبات الدخل")
            )

    passed = all(c["status"] != "fail" for c in checks)
    return {"passed": passed, "checks": checks, "warnings": warnings}
