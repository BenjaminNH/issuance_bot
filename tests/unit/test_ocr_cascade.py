from __future__ import annotations

from pathlib import Path

from issuance_bot.services.ocr_cascade import OcrCascade, OcrCascadeError


class _TencentHitProvider:
    provider_name = "tencent_ocr"

    def __init__(self) -> None:
        self.calls = 0

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        self.calls += 1
        return {
            "provider": "tencent_ocr",
            "doc_type": "vehicle_license",
            "confidence": None,
            "fields_json": {"FrontInfo": {"PlateNo": "粤B12345"}},
            "raw_response": {"classify": {"Response": {"ClassifyDetectInfos": [{"Type": "VehicleLicenseFront"}]}}},
        }


class _TencentOtherProvider:
    provider_name = "tencent_ocr"

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        return {
            "provider": "tencent_ocr",
            "doc_type": "other",
            "confidence": None,
            "fields_json": {},
            "raw_response": {"classify": {"Response": {"ClassifyDetectInfos": [{"Type": ""}]}}},
        }


class _BaiduVehicleCertificateProvider:
    provider_name = "baidu_ocr"

    def __init__(self, *, doc_type: str = "vehicle_certificate", fail: bool = False) -> None:
        self.doc_type = doc_type
        self.fail = fail
        self.calls = 0

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("baidu upstream timeout")
        if self.doc_type == "vehicle_certificate":
            return {
                "provider": "baidu_ocr",
                "doc_type": "vehicle_certificate",
                "confidence": None,
                "fields_json": {"vehicle_model": "JH10000DT-2", "vin": "LTUT46WD8T1002029"},
                "raw_response": {"CarModel": "JH10000DT-2"},
            }
        return {
            "provider": "baidu_ocr",
            "doc_type": "other",
            "confidence": None,
            "fields_json": {},
            "raw_response": {"warning": "not vehicle certificate"},
        }


def test_ocr_cascade_returns_tencent_result_when_supported_doc_type(tmp_path: Path) -> None:
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"fake")
    tencent = _TencentHitProvider()
    baidu = _BaiduVehicleCertificateProvider()
    cascade = OcrCascade(primary_provider=tencent, vehicle_certificate_provider=baidu)

    result = cascade.classify_or_detect(image_path)

    assert result["provider"] == "tencent_ocr"
    assert result["doc_type"] == "vehicle_license"
    assert tencent.calls == 1
    assert baidu.calls == 0


def test_ocr_cascade_uses_baidu_vehicle_certificate_when_tencent_returns_other(tmp_path: Path) -> None:
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"fake")
    cascade = OcrCascade(
        primary_provider=_TencentOtherProvider(),
        vehicle_certificate_provider=_BaiduVehicleCertificateProvider(doc_type="vehicle_certificate"),
    )

    result = cascade.classify_or_detect(image_path)

    assert result["provider"] == "baidu_ocr"
    assert result["doc_type"] == "vehicle_certificate"
    assert "cascade" in result["raw_response"]


def test_ocr_cascade_returns_other_when_baidu_also_returns_other(tmp_path: Path) -> None:
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"fake")
    cascade = OcrCascade(
        primary_provider=_TencentOtherProvider(),
        vehicle_certificate_provider=_BaiduVehicleCertificateProvider(doc_type="other"),
    )

    result = cascade.classify_or_detect(image_path)

    assert result["provider"] == "ocr_cascade"
    assert result["doc_type"] == "other"
    assert result["fields_json"] == {}


def test_ocr_cascade_raises_when_baidu_fallback_errors(tmp_path: Path) -> None:
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"fake")
    cascade = OcrCascade(
        primary_provider=_TencentOtherProvider(),
        vehicle_certificate_provider=_BaiduVehicleCertificateProvider(fail=True),
    )

    try:
        cascade.classify_or_detect(image_path)
    except OcrCascadeError:
        pass
    else:
        raise AssertionError("Expected OcrCascadeError when fallback provider errors")

