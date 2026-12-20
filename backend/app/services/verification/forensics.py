import io
from typing import Any

from PIL import Image, ImageFilter, ImageStat

from app.utils.file_storage import read_document_bytes

SUSPICIOUS_EDITORS = (
    "photoshop",
    "gimp",
    "canva",
    "illustrator",
    "picsart",
    "snapseed",
    "photopea",
    "coreldraw",
    "pixelmator",
    "affinity photo",
    "lightroom",
    "paint.net",
)

MIN_IMAGE_DIMENSION = 300
MIN_EDGE_VARIANCE = 3.0
_EXIF_SOFTWARE_TAGS = (305, 11, 315, 270)


def _check(name: str, status: str, reason: str, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "layer": "forensics",
        "name": name,
        "status": status,
        "reason": reason,
        "evidence": evidence or {},
    }


def run_image_forensics_check(file_path: str) -> dict[str, Any]:
    """Run deterministic Pillow forensics (integrity, dimensions, editor metadata, sharpness)."""
    try:
        image_bytes = read_document_bytes(file_path)
    except FileNotFoundError:
        return {
            "passed": False,
            "checks": [
                _check("image_integrity", "fail", "ملف المستند غير موجود على الخادم", {"file_path": file_path}),
            ],
            "metrics": {},
        }

    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img.load()
            width, height = img.size
            img_format = img.format or "unknown"

            checks: list[dict[str, Any]] = [
                _check(
                    "image_integrity",
                    "pass",
                    "ملف الصورة سليم وقابل للقراءة",
                    {"format": img_format, "width": width, "height": height},
                )
            ]

            if width < MIN_IMAGE_DIMENSION or height < MIN_IMAGE_DIMENSION:
                checks.append(
                    _check(
                        "image_resolution",
                        "fail",
                        f"أبعاد الصورة ({width}×{height}) أقل من الحد الأدنى المطلوب ({MIN_IMAGE_DIMENSION}×{MIN_IMAGE_DIMENSION} بكسل)",
                        {"width": width, "height": height, "min_dimension": MIN_IMAGE_DIMENSION},
                    )
                )
            else:
                checks.append(
                    _check(
                        "image_resolution",
                        "pass",
                        "دقة وأبعاد الصورة مناسبة للفحص",
                        {"width": width, "height": height},
                    )
                )

            # Scan EXIF + PNG/info metadata for editing software footprints
            matched_editors: list[str] = []
            scanned_tags: dict[str, str] = {}
            exif = img.getexif()
            if exif:
                for tag_id in _EXIF_SOFTWARE_TAGS:
                    val = exif.get(tag_id)
                    if val is not None:
                        val_str = str(val)
                        scanned_tags[f"exif_{tag_id}"] = val_str[:200]
                        lower = val_str.lower()
                        for editor in SUSPICIOUS_EDITORS:
                            if editor in lower and editor not in matched_editors:
                                matched_editors.append(editor)

            for key, val in (img.info or {}).items():
                if isinstance(val, (str, bytes)):
                    val_str = val.decode("utf-8", errors="ignore") if isinstance(val, bytes) else val
                    lower = val_str.lower()
                    for editor in SUSPICIOUS_EDITORS:
                        if editor in lower and editor not in matched_editors:
                            matched_editors.append(editor)
                            scanned_tags[f"info_{key}"] = val_str[:200]

            if matched_editors:
                checks.append(
                    _check(
                        "metadata_tampering",
                        "fail",
                        f"تم رصد بصمة برنامج تعديل صور في بيانات الملف ({', '.join(matched_editors)})",
                        {"matched_editors": matched_editors, "tags": scanned_tags},
                    )
                )
            else:
                checks.append(
                    _check(
                        "metadata_tampering",
                        "pass",
                        "لم يتم رصد آثار لبرامج تعديل الصور في البيانات الوصفية للملف",
                        {"tags_checked": len(scanned_tags)},
                    )
                )

            # Edge-variance sharpness / blank-image check (crop 2px border to avoid FIND_EDGES frame artifacts)
            gray = img.convert("L")
            gray_stddev = float(ImageStat.Stat(gray).stddev[0])
            edges = gray.filter(ImageFilter.FIND_EDGES)
            if width > 4 and height > 4:
                edges = edges.crop((2, 2, width - 2, height - 2))
            edge_stddev = float(ImageStat.Stat(edges).stddev[0])
            if gray_stddev < 5.0 or edge_stddev < MIN_EDGE_VARIANCE:
                checks.append(
                    _check(
                        "image_sharpness",
                        "fail",
                        "الصورة غير واضحة أو فارغة أو مطموسة التفاصيل بدرجة تمنع التحقق",
                        {
                            "gray_stddev": round(gray_stddev, 3),
                            "edge_stddev": round(edge_stddev, 3),
                            "min_edge_variance": MIN_EDGE_VARIANCE,
                        },
                    )
                )
            else:
                checks.append(
                    _check(
                        "image_sharpness",
                        "pass",
                        "وضوح تفاصيل وحدود النص في الصورة مقبول",
                        {
                            "gray_stddev": round(gray_stddev, 3),
                            "edge_stddev": round(edge_stddev, 3),
                        },
                    )
                )

            passed = all(c["status"] != "fail" for c in checks)
            return {
                "passed": passed,
                "checks": checks,
                "metrics": {
                    "width": width,
                    "height": height,
                    "format": img_format,
                    "edge_stddev": round(edge_stddev, 3),
                    "matched_editors": matched_editors,
                },
            }
    except Exception as exc:
        return {
            "passed": False,
            "checks": [
                _check(
                    "image_integrity",
                    "fail",
                    f"تعذر قراءة ملف الصورة أو الملف تالف: {exc}",
                    {"file_path": file_path},
                )
            ],
            "metrics": {},
        }
