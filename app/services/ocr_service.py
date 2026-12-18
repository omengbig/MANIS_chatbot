import io
import re
from typing import Dict, Optional

from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from pypdf import PdfReader
from app.core.config import settings


class ReceiptOCRService:
    def extract(self, content: bytes, content_type: str) -> Dict[str, Optional[str]]:
        text = ""
        if content_type == "application/pdf":
            text = self._extract_pdf(content)
        else:
            try:
                converted_pdf = self._convert_image_to_pdf(content)
                if converted_pdf:
                    text = self._extract_pdf(converted_pdf)
            except Exception:
                text = ""

        if len(text.strip()) < 40:
            vision_text = self._extract_with_vision(
                content,
                content_type if content_type != "application/pdf" else "application/pdf",
            )
            if vision_text:
                text = vision_text

        normalized = re.sub(r"[ \t]+", " ", text)
        normalized = re.sub(r"\n{3,}", "\n\n", normalized)
        extracted_date = self._extract_date(normalized)
        extracted_time = self._extract_time(normalized)
        if extracted_date and extracted_time:
            extracted_date = f"{extracted_date} {extracted_time}"
        elif extracted_time and not extracted_date:
            extracted_date = extracted_time
        return {
            "ocr_text": normalized.strip() or None,
            "ocr_date": extracted_date,
            "ocr_time": extracted_time,
            "ocr_reference_id": self._extract_reference(normalized),
            "ocr_amount": self._extract_amount(normalized),
            "recipient_name": self._extract_recipient(normalized),
        }

    def _convert_image_to_pdf(self, content: bytes) -> Optional[bytes]:
        try:
            image = Image.open(io.BytesIO(content))
            if getattr(image, "n_frames", 1) > 1:
                image.seek(0)
            image = ImageOps.exif_transpose(image).convert("RGB")

            width, height = image.size
            if max(width, height) < 1800:
                scale = 2
                image = image.resize(
                    (width * scale, height * scale),
                    Image.Resampling.LANCZOS,
                )

            image = ImageOps.autocontrast(image)
            image = ImageEnhance.Contrast(image).enhance(1.35)
            image = image.filter(ImageFilter.SHARPEN)

            output = io.BytesIO()
            image.save(output, format="PDF", resolution=300.0)
            return output.getvalue()
        except Exception:
            return None

    def _extract_pdf(self, content: bytes) -> str:
        text = ""
        try:
            reader = PdfReader(io.BytesIO(content))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception:
            text = ""

        if len(text.strip()) >= 40:
            return text

        try:
            from pdf2image import convert_from_bytes
            import pytesseract
            import shutil
            import os

            tesseract_cmd = shutil.which("tesseract")
            if not tesseract_cmd:
                candidates = [
                    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
                ]
                tesseract_cmd = next((path for path in candidates if os.path.isfile(path)), None)
            if tesseract_cmd:
                pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

            pages = convert_from_bytes(content, dpi=300, fmt="jpeg")
            variants = []
            for page in pages:
                page = ImageOps.autocontrast(page.convert("RGB"))
                variants.append(
                    pytesseract.image_to_string(
                        page,
                        config="--oem 3 --psm 6",
                    )
                )
                variants.append(
                    pytesseract.image_to_string(
                        page,
                        config="--oem 3 --psm 11",
                    )
                )
            text = max(variants, key=lambda value: len(value.strip()))
        except Exception:
            text = ""

        return text

    def _extract_with_vision(self, content: bytes, content_type: str) -> str:
        if not settings.GEMINI_API_KEY:
            return ""
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=settings.GEMINI_API_KEY)
            prompt = (
                "Extract every visible text from this receipt or payment image. "
                "Preserve labels and values on separate lines. "
                "Do not summarize or infer missing values."
            )
            for model_name in (
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-2.5-flash-lite",
            ):
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=[
                            types.Part.from_bytes(data=content, mime_type=content_type),
                            prompt,
                        ],
                    )
                    text = (response.text or "").strip()
                    if text:
                        return text
                except Exception:
                    continue
            return ""
        except Exception:
            return ""

    def _extract_time(self, text: str) -> Optional[str]:
        patterns = [
            r"\b(\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM|am|pm))\b",
            r"\b(\d{1,2}:\d{2}(?::\d{2})?)\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                value = re.sub(r"\s+", "", match.group(1)).upper()
                if value.endswith("AM") or value.endswith("PM"):
                    return value[:-2] + " " + value[-2:]
                return value
        return None

    def _extract_date(self, text: str) -> Optional[str]:
        patterns = [
            r"\b(?:date|tarikh)\s*[:\-]?\s*(\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4})\b",
            r"\b(\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4})\b",
            r"\b(\d{4}[\/\-]\d{1,2}[\/\-]\d{1,2})\b",
            r"\b(\d{1,2}(?:st|nd|rd|th)?[\s,\-]+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)[\s,\-]+\d{2,4})\b",
            r"\b((?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)[\s,\-]+\d{1,2}(?:st|nd|rd|th)?[\s,\-]+\d{2,4})\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1)
        return None

    def _extract_reference(self, text: str) -> Optional[str]:
        for line in text.splitlines():
            match = re.match(
                r"^\s*(?:receipt|ref(?:erence)?(?:\s*(?:no|number|id))?|transaction(?:\s*(?:no|number|id))?)"
                r"\s*(?:id|no|number)?\s*[:#\-]?\s*(.+?)\s*$",
                line,
                re.IGNORECASE,
            )
            if match:
                value = match.group(1).strip()
                if len(value) >= 4:
                    return value
        patterns = [
            r"\b(?:receipt|ref(?:erence)?(?:\s*(?:no|number|id))?|transaction(?:\s*(?:no|number|id))?)\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-_/]{5,})",
            r"\b([A-Z]{2,}[0-9][A-Z0-9\-_/]{4,})\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return None

    def _extract_amount(self, text: str) -> Optional[str]:
        patterns = [
            r"\b(?:total(?:\s+amount)?|amount\s+paid|payment\s+amount|grand\s+total)\b\s*[:\-]?\s*(?:RM|MYR|\$)?\s*([0-9][0-9,]*\.[0-9]{2}|[0-9][0-9,]*)",
            r"\b(?:RM|MYR)\s*([0-9][0-9,]*\.[0-9]{2}|[0-9][0-9,]*)\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).replace(",", "")
        return None

    def _extract_recipient(self, text: str) -> Optional[str]:
        lines = [re.sub(r"\s+", " ", line).strip(" \t:-•") for line in text.splitlines()]
        label_patterns = (
            r"recipient(?:['’]s)?\s*name",
            r"recipient",
            r"payee",
            r"beneficiary",
            r"received\s+by",
            r"account\s+(?:name|holder)",
            r"to",
        )
        labels = re.compile(
            r"^(?:"
            + "|".join(label_patterns)
            + r")(?:\s*[:\-]\s*|\s*$)",
            re.IGNORECASE,
        )

        for index, line in enumerate(lines):
            inline_match = re.match(
                r"^(?:to)\s+([A-Za-z][A-Za-z .&/'’_-]{2,100})$",
                line,
                re.IGNORECASE,
            )
            if inline_match:
                candidate = inline_match.group(1).strip()
                if candidate:
                    return candidate

            label_match = labels.match(line)
            if not label_match:
                continue

            inline_value = re.sub(
                r"^(?:recipient(?:['’]s)?\s*name|recipient|payee|beneficiary|"
                r"received\s+by|account\s+(?:name|holder)|to)\s*[:\-]?\s*",
                "",
                line,
                flags=re.IGNORECASE,
            ).strip()
            if inline_value:
                return inline_value

            if index + 1 < len(lines):
                candidate = lines[index + 1]
                if candidate and not labels.match(candidate):
                    candidate = re.sub(r"\s{2,}.*$", "", candidate).strip()
                    if re.match(r"[A-Za-z][A-Za-z .&/'’_-]{2,100}$", candidate):
                        return candidate

        patterns = [
            r"(?im)^\s*(?:recipient(?:['’]s)?\s*name|recipient|payee|beneficiary|received\s+by|account\s+(?:name|holder))\s*[:\-]?\s*$"
            r"\s*\n\s*([A-Za-z][A-Za-z0-9 .&/'’_-]{2,100})\s*$",
            r"(?im)^\s*(?:recipient(?:['’]s)?\s*name|recipient|payee|beneficiary|received\s+by|account\s+(?:name|holder))\s*[:\-]\s*"
            r"([A-Za-z][A-Za-z0-9 .&/'’_-]{2,100})\s*$",
            r"(?im)^([A-Z][A-Z][A-Za-z .&'-]{2,80})\s*\n\s*To\s*$",
            r"(?im)^\s*To\s*:?\s*\n\s*([A-Za-z][A-Za-z .&'-]{2,80})\s*$",
            r"\b(?:recipient\s+name|recipient|payee|beneficiary|received\s+by|to)\s*[:\-]\s*([A-Z][A-Z\s.&'-]{2,80})",
            r"\b(?:account\s+(?:name|holder))\s*[:\-]\s*([A-Z][A-Z\s.&'-]{2,80})",
            r"(?im)^\s*To\s*[:\-]\s*\n\s*([A-Z][A-Za-z .&'-]{2,80})\s*$",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
            if match:
                value = re.split(r"\n|  ", match.group(1).strip())[0]
                value = re.sub(r"\s+", " ", value).strip(" .:-•")
                if value and not re.search(
                    r"^(recipient(?:['’]s)?\s*name|recipient|payee|beneficiary|"
                    r"received\s+by|account\s+(?:name|holder)|to)$",
                    value,
                    re.IGNORECASE,
                ):
                    return value
        return None
