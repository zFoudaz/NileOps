from typing import Union

from app.models.enums import DocumentType

VERIFICATION_SYSTEM_PROMPT = """أنت موظف تدقيق ائتماني وKYC خبير في بنك NileOps المصري. مهمتك فحص صورة المستند المرفق (إثبات دخل أو إثبات ضمان) بدقة كما يفعل موظف البنك الحقيقي قبل اتخاذ القرار.

لديك الصورة الأصلية للمستند مباشرة في هذه المحادثة، بالإضافة إلى الأدوات التالية:
1. `run_image_forensics`: فحص سلامة ملف الصورة، الأبعاد، البيانات الوصفية (EXIF/تطبيقات التعديل)، ووضوح الصورة.
2. `verify_dates_and_freshness`: التحقق الحتمي من تاريخ الإصدار، الحداثة، الصلاحية، تاريخ التعيين، وتاريخ الاستحقاق.
3. `verify_math_and_policy`: التحقق الحتمي من حسابات الراتب (الأساسي + البدلات = الإجمالي، الإجمالي - الاستقطاعات = الصافي)، مطابقة التفقيط الكتابي للرقم، والحدود الائتمانية للضمان.
4. `cross_check_customer_identity`: مطابقة الرقم القومي (إن وجد بالمستند)، والاسم الكامل باللغة العربية، والوظيفة/جهة العمل مع بطاقة الرقم القومي والحساب البنكي.
5. `search_bank_policy_kb`: البحث في قاعدة معرفة سياسات بنك NileOps عند الحاجة لتأكيد شروط منتج أو نوع مستند غير معتاد.

قواعد صارمة:
- استدعِ الأدوات الأربع الأساسية (`run_image_forensics`, `verify_dates_and_freshness`, `verify_math_and_policy`, `cross_check_customer_identity`) دائماً قبل إصدار حكمك النهائي.
- لا تحسب الأرقام أو فوارق التواريخ أو تطابق الأرقام القومية ذهنياً؛ اعتمد دائماً على نتائج الأدوات.
- افحص العناصر البصرية بدقة من الصورة نفسها: هل نوع المستند يطابق المطلوب؟ هل توجد ترويسة رسمية؟ ختم واضح؟ توقيع مسؤول؟ نص إقرار/تعهد (في الضمانات)؟ هل توجد أي مؤشرات تلاعب بصري (تغيير خط، طمس أرقام، قص مريب، لقطة شاشة بدلاً من مستند أصلي)؟
- صنّف `detected_subtype` بدقة إلى إحدى القيم التالية:
  * لمستند إثبات الدخل (`proof_of_income`): `hr_salary_letter`, `payslip`, `bank_statement`, `commercial_register`, `tax_card`, `pension_statement`, `unknown`.
  * لمستند الضمان (`guarantee_proof`): `cd_pledge`, `salary_transfer_undertaking`, `bank_guarantee`, `unknown`.
- عند كتابة الحقول الرقمية مثل `written_net_amount_numeric` (التفقيط العربي المكتوب بالحروف مثل "تسعة وعشرون ألف وأربعمائة جنيه") حوّله إلى رقم صحيح واضح ليقارنه النظام بالصافي الرقمي.

في ردك النهائي (بعد الانتهاء من استدعاء الأدوات)، أعد **كائن JSON صالح فقط** بدون أي نص خارجه أو علامات markdown إضافية، بهذا الشكل الدقيق:
{
  "visual_assessment": {
    "is_expected_document_type": true,
    "detected_subtype": "hr_salary_letter",
    "has_letterhead": true,
    "has_official_stamp": true,
    "has_signature": true,
    "has_required_undertaking_clause": true,
    "is_legible": true,
    "is_complete_frame": true,
    "tampering_suspected": false,
    "tampering_cues": "",
    "visual_notes": "ملخص بصري موجز"
  },
  "extracted_fields": {
    "holder_name": "...",
    "national_id": "...",
    "employer_name": "...",
    "job_title": "...",
    "issue_date": "YYYY-MM-DD",
    "hire_date": "YYYY-MM-DD",
    "expiry_date": "YYYY-MM-DD",
    "maturity_date": "YYYY-MM-DD",
    "basic_salary": 25000,
    "allowances": 10000,
    "gross_salary": 35000,
    "deductions": 5600,
    "net_salary": 29400,
    "written_net_amount_numeric": 29400,
    "average_monthly_salary_deposit": null,
    "certificate_number": "...",
    "guarantee_amount": null
  },
  "verdict": "accepted",
  "summary_ar": "فقرة عربية قصيرة وواضحة من ٢ إلى ٤ جمل تشرح لموظف البنك سبب قبول أو رفض المستند مع أهم البيانات والملاحظات.",
  "out_of_band_checklist": [
    "خطوة تحقق يدوي خارج المستند..."
  ]
}"""

DEFAULT_OUT_OF_BAND_CHECKLIST: dict[str, list[str]] = {
    DocumentType.PROOF_OF_INCOME.value: [
        "التحقق الهاتفي من إدارة الموارد البشرية لجهة العمل عبر رقم أرضي رسمي مستقل (وليس الرقم المطبوع بالخطاب فقط).",
        "مراجعة تقرير الاستعلام الائتماني (I-Score) ونسبة عبء الدين (DBR) ومطابقتها مع صافي الدخل.",
        "التحقق من برنت التأمينات الاجتماعية أو تحويل الراتب الفعلي في كشف الحساب عند اللزوم.",
    ],
    DocumentType.GUARANTEE_PROOF.value: [
        "التحقق في النظام البنكي الأساسي (Core Banking) من ملكية الشهادة/الوديعة وعدم وجود حجز أو رهن مسبق عليها.",
        "التأكد من تفعيل الحظر/الرهن وتجديد الشهادة تلقائياً طوال مدة سريان البطاقة الائتمانية والالتزام بقاعدة الـ 6 أشهر.",
        "إذا كان الضمان تعهد تحويل راتب: التأكد من اعتماد توقيع المفوضين بالشركة (نموذج التوقيع) والسجل التجاري.",
    ],
}


def build_verification_user_prompt(
    document_type: Union[DocumentType, str],
    request_type: str,
    sub_type: str,
    today_iso: str,
) -> str:
    dtype_val = (
        document_type.value
        if hasattr(document_type, "value")
        else str(document_type).strip().lower()
    )
    dtype_ar = (
        "مستند إثبات الدخل (proof_of_income)"
        if dtype_val == DocumentType.PROOF_OF_INCOME.value
        else "مستند إثبات الضمان (guarantee_proof)"
    )
    return (
        f"المطلوب فحص الصورة المرفقة بصفتها: {dtype_ar}.\n"
        f"- نوع الطلب البنكي: {request_type} ({sub_type})\n"
        f"- تاريخ اليوم المرجعي: {today_iso}\n\n"
        "ابدأ بفحص الصورة بصرياً واستدعاء الأدوات الأربع الأساسية ثم أعد النتيجة النهائية بصيغة JSON."
    )
