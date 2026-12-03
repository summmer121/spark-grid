from __future__ import annotations

import base64
import binascii
import json
import re
import time
import urllib.error
import urllib.request
import uuid
from typing import Any
from urllib.parse import urlparse, urlunparse


MAX_PROMPT_CHARS = 4000
MAX_NEGATIVE_PROMPT_CHARS = 4000
MAX_IMAGES = 4
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_EDIT_IMAGES = 4
MAX_EDIT_IMAGE_BYTES = 8 * 1024 * 1024
MAX_EDIT_IMAGE_TOTAL_BYTES = 24 * 1024 * 1024
SIZE_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
AIGC_TIMEOUT_SECONDS = 300.0
DATA_IMAGE_RE = re.compile(
    r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\s]+)$"
)


class AigcError(RuntimeError):
    """Raised when image generation cannot be completed."""


def _image_mime_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise AigcError("模型返回了无法识别的图片格式")


class ModelAIGC:
    @staticmethod
    def normalize_endpoint(value: Any) -> str:
        raw = str(value or "").strip()
        if not raw:
            raise AigcError("请填写 API Base URL")
        if len(raw) > 1000:
            raise AigcError("API Base URL 过长")
        parsed = urlparse(raw)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise AigcError("API Base URL 必须是有效的 HTTP/HTTPS 地址")
        path = parsed.path.rstrip("/")
        for suffix in ("/images/generations", "/models"):
            if path.endswith(suffix):
                path = path[: -len(suffix)]
                break
        if not path.endswith("/v1"):
            path += "/v1"
        return urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                path,
                "",
                "",
                "",
            )
        ).rstrip("/")

    @staticmethod
    def _api_key(value: Any) -> str:
        key = str(value or "").strip()
        if len(key) > 512:
            raise AigcError("API Key 过长（最多 512 字符）")
        return key

    @staticmethod
    def _request(
        endpoint: str,
        path: str,
        payload: dict[str, Any] | None,
        api_key: str,
    ):
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            endpoint + path,
            data=data,
            headers=headers,
            method="POST" if data else "GET",
        )
        try:
            return urllib.request.urlopen(request, timeout=AIGC_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as exc:
            detail = exc.read(800).decode("utf-8", "replace")
            raise AigcError(
                f"图片服务返回 {exc.code}: {detail[:400]}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AigcError(f"无法连接图片服务: {exc}") from exc

    @staticmethod
    def _request_multipart(
        endpoint: str,
        path: str,
        fields: dict[str, Any],
        files: list[tuple[str, str, bytes]],
        api_key: str,
    ):
        boundary = f"----SparkGrid{uuid.uuid4().hex}"
        chunks: list[bytes] = []
        for name, value in fields.items():
            if value is None:
                continue
            chunks.extend(
                [
                    f"--{boundary}\r\n".encode(),
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                    str(value).encode("utf-8"),
                    b"\r\n",
                ]
            )
        for index, (mime_type, original_name, binary) in enumerate(files, start=1):
            extension = {
                "image/png": "png",
                "image/jpeg": "jpg",
                "image/webp": "webp",
            }.get(mime_type, "png")
            safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", original_name or "")
            if not safe_name:
                safe_name = f"reference-{index}.{extension}"
            chunks.extend(
                [
                    f"--{boundary}\r\n".encode(),
                    (
                        f'Content-Disposition: form-data; name="image"; '
                        f'filename="{safe_name}"\r\n'
                    ).encode(),
                    f"Content-Type: {mime_type}\r\n\r\n".encode(),
                    binary,
                    b"\r\n",
                ]
            )
        chunks.append(f"--{boundary}--\r\n".encode())
        body = b"".join(chunks)
        headers = {
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(
            endpoint + path,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            return urllib.request.urlopen(request, timeout=AIGC_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as exc:
            detail = exc.read(800).decode("utf-8", "replace")
            raise AigcError(
                f"图片编辑服务返回 {exc.code}: {detail[:400]}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AigcError(f"无法连接图片编辑服务: {exc}") from exc

    def info(
        self,
        endpoint: Any,
        api_key: Any = None,
    ) -> dict[str, Any]:
        base = self.normalize_endpoint(endpoint)
        key = self._api_key(api_key)
        response = self._request(base, "/models", None, key)
        try:
            raw = response.read(2 * 1024 * 1024)
        finally:
            response.close()
        try:
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        except ValueError as exc:
            raise AigcError("模型列表返回了无效 JSON") from exc
        models: list[str] = []
        for item in payload.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                model_id = str(item["id"])
                if model_id not in models:
                    models.append(model_id)
        return {
            "available": True,
            "endpoint": base,
            "models": models,
            "error": "",
        }

    @staticmethod
    def _optional_int(
        value: Any,
        label: str,
        minimum: int,
        maximum: int,
    ) -> int | None:
        if value in (None, ""):
            return None
        if isinstance(value, bool):
            raise AigcError(f"{label}格式无效")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise AigcError(f"{label}格式无效") from exc
        if not minimum <= parsed <= maximum:
            raise AigcError(f"{label}必须在 {minimum} 到 {maximum} 之间")
        return parsed

    @staticmethod
    def _optional_float(
        value: Any,
        label: str,
        minimum: float,
        maximum: float,
    ) -> float | None:
        if value in (None, ""):
            return None
        if isinstance(value, bool):
            raise AigcError(f"{label}格式无效")
        try:
            parsed = float(value)
        except (TypeError, ValueError) as exc:
            raise AigcError(f"{label}格式无效") from exc
        if not minimum <= parsed <= maximum:
            raise AigcError(f"{label}必须在 {minimum} 到 {maximum} 之间")
        return parsed

    def _build_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise AigcError("提示词不能为空")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise AigcError(f"提示词最多 {MAX_PROMPT_CHARS} 个字符")

        size = str(body.get("size") or "1024x1024").strip().lower()
        match = SIZE_RE.fullmatch(size)
        if not match:
            raise AigcError("图片尺寸格式应为 宽x高，例如 1024x1024")
        width, height = (int(match.group(1)), int(match.group(2)))
        if not (
            256 <= width <= 2048
            and 256 <= height <= 2048
            and width % 8 == 0
            and height % 8 == 0
        ):
            raise AigcError("图片宽高必须在 256–2048 像素之间且能被 8 整除")

        count = self._optional_int(body.get("n"), "生成数量", 1, MAX_IMAGES) or 1
        payload: dict[str, Any] = {
            "prompt": prompt,
            "size": f"{width}x{height}",
            "n": count,
            "response_format": "b64_json",
        }
        model = str(body.get("model") or "").strip()
        if model:
            payload["model"] = model
        negative_prompt = str(body.get("negative_prompt") or "").strip()
        if len(negative_prompt) > MAX_NEGATIVE_PROMPT_CHARS:
            raise AigcError(
                f"负面提示词最多 {MAX_NEGATIVE_PROMPT_CHARS} 个字符"
            )
        if negative_prompt:
            payload["negative_prompt"] = negative_prompt
        steps = self._optional_int(
            body.get("num_inference_steps"), "推理步数", 1, 200
        )
        guidance = self._optional_float(
            body.get("guidance_scale"), "引导系数", 0.0, 30.0
        )
        seed = self._optional_int(body.get("seed"), "随机种子", 0, 2_147_483_647)
        if steps is not None:
            payload["num_inference_steps"] = steps
        if guidance is not None:
            payload["guidance_scale"] = guidance
        if seed is not None:
            payload["seed"] = seed
        return payload

    def generate(
        self,
        body: dict[str, Any],
        api_key: str | None = None,
    ) -> dict[str, Any]:
        endpoint = self.normalize_endpoint(body.get("endpoint"))
        key = self._api_key(api_key or body.get("api_key"))
        payload = self._build_payload(body)
        started = time.perf_counter()
        response = self._request(
            endpoint,
            "/images/generations",
            payload,
            key,
        )
        return self._parse_response(response, payload, started, endpoint)

    @staticmethod
    def _parse_edit_images(values: Any) -> list[tuple[str, str, bytes]]:
        if not isinstance(values, list) or not values:
            raise AigcError("图片编辑至少需要上传一张参考图")
        if len(values) > MAX_EDIT_IMAGES:
            raise AigcError(f"最多上传 {MAX_EDIT_IMAGES} 张参考图")
        images: list[tuple[str, str, bytes]] = []
        total = 0
        for index, value in enumerate(values, start=1):
            if not isinstance(value, dict):
                continue
            data_url = str(value.get("data_url") or "").strip()
            match = DATA_IMAGE_RE.fullmatch(data_url)
            if not match:
                raise AigcError(f"第 {index} 张参考图格式无效")
            mime_type, encoded = match.groups()
            try:
                binary = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError, binascii.Error) as exc:
                raise AigcError(f"第 {index} 张参考图 Base64 无效") from exc
            if len(binary) > MAX_EDIT_IMAGE_BYTES:
                raise AigcError(f"第 {index} 张参考图不能超过 8 MB")
            total += len(binary)
            if total > MAX_EDIT_IMAGE_TOTAL_BYTES:
                raise AigcError("参考图总大小不能超过 24 MB")
            images.append(
                (mime_type, str(value.get("name") or f"reference-{index}"), binary)
            )
        if not images:
            raise AigcError("没有有效的参考图")
        return images

    def generate_edit(
        self,
        body: dict[str, Any],
        api_key: str | None = None,
    ) -> dict[str, Any]:
        endpoint = self.normalize_endpoint(body.get("endpoint"))
        key = self._api_key(api_key or body.get("api_key"))
        payload = self._build_payload(body)
        files = self._parse_edit_images(body.get("images"))
        started = time.perf_counter()
        response = self._request_multipart(
            endpoint,
            "/images/edits",
            payload,
            files,
            key,
        )
        result = self._parse_response(response, payload, started, endpoint)
        result["mode"] = "edit"
        result["reference_count"] = len(files)
        return result

    @staticmethod
    def _parse_response(
        response: Any,
        payload: dict[str, Any],
        started: float,
        endpoint: str,
    ) -> dict[str, Any]:
        try:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        finally:
            response.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise AigcError("模型返回的图片响应过大")
        try:
            result = json.loads(raw.decode("utf-8", "replace") or "{}")
        except ValueError as exc:
            raise AigcError("模型返回了无效的图片响应") from exc
        images: list[dict[str, Any]] = []
        for item in result.get("data") or []:
            if not isinstance(item, dict):
                continue
            encoded = str(item.get("b64_json") or "").strip()
            if not encoded:
                continue
            try:
                binary = base64.b64decode(encoded)
            except (ValueError, TypeError, binascii.Error) as exc:
                raise AigcError("模型返回了无效的 Base64 图片") from exc
            images.append(
                {
                    "b64_json": encoded,
                    "mime_type": _image_mime_type(binary),
                    "revised_prompt": str(item.get("revised_prompt") or ""),
                    "bytes": len(binary),
                }
            )
        if not images:
            raise AigcError("模型没有返回可用的图片")
        total_ms = (time.perf_counter() - started) * 1000.0
        return {
            "ok": True,
            "created": result.get("created"),
            "endpoint": endpoint,
            "model": payload.get("model", ""),
            "mode": "generate",
            "images": images,
            "metrics": {
                "count": len(images),
                "size": payload["size"],
                "total_ms": round(total_ms, 1),
            },
        }
