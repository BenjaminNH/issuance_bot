from __future__ import annotations

import json
from pathlib import Path

import httpx

from issuance_bot.adapters.ocr.tencent_cloud.adapter import TencentCloudOcrAdapter, TencentCloudOcrError


def test_tencent_cloud_ocr_adapter_classifies_and_detects_vehicle_license(tmp_path: Path) -> None:
    image_path = tmp_path / "vehicle-license.jpg"
    image_path.write_bytes(b"fake-image")
    observed_actions: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed_actions.append(request.headers["X-TC-Action"])
        if request.headers["X-TC-Action"] == "ClassifyDetectOCR":
            return httpx.Response(
                200,
                json={
                    "Response": {
                        "ClassifyDetectInfos": [{"Name": "行驶证主页", "Type": "VehicleLicenseFront"}],
                        "RequestId": "req-classify",
                    }
                },
            )
        if request.headers["X-TC-Action"] == "VehicleLicenseOCR":
            payload = json.loads(request.content.decode("utf-8"))
            assert payload["CardSide"] == "DOUBLE"
            return httpx.Response(
                200,
                json={
                    "Response": {
                        "FrontInfo": {"PlateNo": "粤B12345", "Owner": "张三"},
                        "BackInfo": None,
                        "RequestId": "req-vehicle",
                    }
                },
            )
        raise AssertionError(f"Unexpected action: {request.headers['X-TC-Action']}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = TencentCloudOcrAdapter(
        secret_id="secret-id",
        secret_key="secret-key",
        http_client=client,
    )

    result = adapter.classify_or_detect(image_path)

    assert observed_actions == ["ClassifyDetectOCR", "VehicleLicenseOCR"]
    assert result["provider"] == "tencent_ocr"
    assert result["doc_type"] == "vehicle_license"
    assert result["fields_json"]["FrontInfo"]["PlateNo"] == "粤B12345"
    assert result["raw_response"]["classify"]["Response"]["RequestId"] == "req-classify"
    assert result["raw_response"]["detect"]["Response"]["RequestId"] == "req-vehicle"


def test_tencent_cloud_ocr_adapter_returns_other_for_unsupported_classification(tmp_path: Path) -> None:
    image_path = tmp_path / "other-image.jpg"
    image_path.write_bytes(b"fake-image")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Response": {
                    "ClassifyDetectInfos": [{"Name": "其它", "Type": ""}],
                    "RequestId": "req-classify",
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = TencentCloudOcrAdapter(
        secret_id="secret-id",
        secret_key="secret-key",
        http_client=client,
    )

    result = adapter.classify_or_detect(image_path)

    assert result["doc_type"] == "other"
    assert result["fields_json"] == {}
    assert result["raw_response"]["detect"] is None


def test_tencent_cloud_ocr_adapter_wraps_non_json_error_response(tmp_path: Path) -> None:
    image_path = tmp_path / "vehicle-license.jpg"
    image_path.write_bytes(b"fake-image")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>bad gateway</html>")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = TencentCloudOcrAdapter(
        secret_id="secret-id",
        secret_key="secret-key",
        http_client=client,
    )

    try:
        adapter.classify_or_detect(image_path)
    except TencentCloudOcrError as exc:
        assert "502" in str(exc)
    else:
        raise AssertionError("Expected TencentCloudOcrError for non-JSON error response")
