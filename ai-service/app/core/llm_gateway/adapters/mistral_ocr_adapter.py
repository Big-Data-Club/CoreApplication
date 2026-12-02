"""One rendered page per call; credentials, fallback and accounting belong to Gateway."""
import base64
import binascii
import re

import httpx

from app.core.llm_gateway.adapters.base import LLMAdapter
from app.core.llm_gateway.errors import AuthError, ProviderError, RateLimitedError
from app.core.llm_gateway.types import Usage


class MistralOCRAdapter(LLMAdapter):
    async def chat(self, *, model, messages, temperature, max_tokens, json_mode, extra):
        images = [part.get("image_url", {}).get("url")
                  for message in messages if isinstance(message.get("content"), list)
                  for part in message["content"] if isinstance(part, dict) and part.get("type") == "image_url"]
        if len(images) != 1 or not isinstance(images[0], str):
            raise ProviderError("OCR requires exactly one inline page image", retryable=False)
        image = images[0]
        if not re.match(r"^data:image/(png|jpeg|webp);base64,", image) or len(image) > 14 * 1024 * 1024:
            raise ProviderError("OCR page must be an inline image under 10 MiB", retryable=False)
        try:
            decoded = base64.b64decode(image.split(",", 1)[1], validate=True)
            if not decoded or len(decoded) > 10 * 1024 * 1024:
                raise ValueError("Image size")
        except (ValueError, binascii.Error):
            raise ProviderError("Invalid inline OCR image", retryable=False) from None
        base = (self.base_url or "https://api.mistral.ai/v1").rstrip("/")
        url = base + ("/ocr" if base.endswith("/v1") else "/v1/ocr")
        body = {"model": model.model_name, "document": {"type": "image_url", "image_url": image},
                "table_format": "html", "include_image_base64": False}
        if model.model_name in {"mistral-ocr-latest", "mistral-ocr-4", "mistral-ocr-4-1"}:
            body["include_blocks"] = True
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=10), trust_env=False, follow_redirects=False) as client:
                response = await client.post(url, headers={"Authorization": f"Bearer {self.api_key}"}, json=body)
        except httpx.HTTPError:
            raise ProviderError("OCR transport failed", retryable=True) from None
        if response.status_code == 429:
            retry = response.headers.get("retry-after", "")
            raise RateLimitedError("OCR rate limited", retry_after=int(retry) if retry.isdigit() else 30)
        if response.status_code in {401, 403}:
            raise AuthError("OCR credentials rejected", status_code=response.status_code)
        if response.status_code >= 400:
            raise ProviderError("OCR provider rejected the request", status_code=response.status_code, retryable=response.status_code >= 500)
        if len(response.content) > 16 * 1024 * 1024:
            raise ProviderError("OCR response exceeds page budget", retryable=False)
        try:
            data = response.json()
            pages = data["pages"]
            if len(pages) != 1 or not isinstance(pages[0]["markdown"], str):
                raise ValueError("Expected exactly one page")
            page = pages[0]
            text = page["markdown"]
            for table in page.get("tables") or []:
                identifier, content = table["id"], table["content"]
                if not isinstance(identifier, str) or not isinstance(content, str) or not content.strip():
                    raise ValueError("Incomplete table")
                text, replaced = re.subn(r"!?\[[^\]]*\]\(" + re.escape(identifier) + r"\)", lambda _: "\n\n" + content + "\n\n", text)
                if not replaced and content not in text:
                    raise ValueError("Table not anchored in the page")
            if re.search(r"!?\[[^\]]*\]\((?:tbl|table)[-\w.]*\)", text):
                raise ValueError("Unresolved table reference")
            # Original PDF raster/vector figures have their own VLM stage. Do
            # not turn OCR's internal image filenames into externally fetched URLs.
            text = re.sub(r"!\[[^\]]*\]\((?:img|image)[-\w.]*\)", "", text)
        except (KeyError, TypeError, ValueError):
            raise ProviderError("OCR returned incomplete page structure", retryable=False) from None
        # Native OCR is page-billed. Preserve provider usage_info in raw; never
        # misreport pages as text tokens or store request data/keys in raw.
        return text.strip(), Usage(), data

    async def stream(self, **kwargs):
        raise ProviderError("Native OCR does not support streaming", retryable=False)
        yield  # pragma: no cover
