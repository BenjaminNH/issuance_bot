from __future__ import annotations

from pathlib import Path

import httpx

from issuance_bot.adapters.ocr.baidu.vehicle_certificate_adapter import (
    BaiduVehicleCertificateOcrAdapter,
    BaiduVehicleCertificateOcrError,
)


def test_baidu_vehicle_certificate_adapter_normalizes_fields(tmp_path: Path) -> None:
    image_path = tmp_path / "vehicle-certificate.jpg"
    image_path.write_bytes(b"fake-image")
    observed_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed_urls.append(str(request.url))
        if request.url.path.endswith("/oauth/2.0/token"):
            return httpx.Response(200, json={"access_token": "token-001", "expires_in": 2592000})
        if request.url.path.endswith("/ocr/v1/vehicle_certificate"):
            payload = request.content.decode("utf-8")
            assert "image=" in payload
            return httpx.Response(
                200,
                json={
                    "CarModel": "JH10000DT-2",
                    "VinNo": "LTUT46WD8T1002029",
                    "EngineNo": "MTDX126ATA0108",
                    "FuelType": "电",
                    "SpeedLimit": "120",
                    "SaddleMass": "175",
                    "TotalWeight": "325",
                    "ManufactureDate": "2026-03-11",
                    "CarBrand": "九号牌",
                },
            )
        raise AssertionError(f"Unexpected URL: {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BaiduVehicleCertificateOcrAdapter(
        api_key="api-key",
        secret_key="secret-key",
        http_client=client,
    )

    result = adapter.classify_or_detect(image_path)

    assert len(observed_urls) == 2
    assert result["provider"] == "baidu_ocr"
    assert result["doc_type"] == "vehicle_certificate"
    assert result["fields_json"]["vehicle_model"] == "JH10000DT-2"
    assert result["fields_json"]["vin"] == "LTUT46WD8T1002029"
    assert result["fields_json"]["engine_number"] == "MTDX126ATA0108"
    assert result["fields_json"]["fuel_type_display"] == "电"


def test_baidu_vehicle_certificate_adapter_returns_other_when_core_fields_missing(tmp_path: Path) -> None:
    image_path = tmp_path / "unknown-image.jpg"
    image_path.write_bytes(b"fake-image")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/2.0/token"):
            return httpx.Response(200, json={"access_token": "token-001"})
        return httpx.Response(200, json={"FuelType": "电"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BaiduVehicleCertificateOcrAdapter(
        api_key="api-key",
        secret_key="secret-key",
        http_client=client,
    )

    result = adapter.classify_or_detect(image_path)

    assert result["doc_type"] == "other"
    assert result["fields_json"] == {}


def test_baidu_vehicle_certificate_adapter_raises_on_api_error(tmp_path: Path) -> None:
    image_path = tmp_path / "vehicle-certificate.jpg"
    image_path.write_bytes(b"fake-image")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/2.0/token"):
            return httpx.Response(200, json={"access_token": "token-001"})
        return httpx.Response(200, json={"error_code": 18, "error_msg": "Open api daily request limit reached"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BaiduVehicleCertificateOcrAdapter(
        api_key="api-key",
        secret_key="secret-key",
        http_client=client,
    )

    try:
        adapter.classify_or_detect(image_path)
    except BaiduVehicleCertificateOcrError as exc:
        assert "error_code" in str(exc)
    else:
        raise AssertionError("Expected BaiduVehicleCertificateOcrError for API error response")
