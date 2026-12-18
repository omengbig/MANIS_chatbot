import re
from typing import Dict, Any, Tuple, Optional, List

# Common given names and surnames (case-insensitive) for chat signatures and isolated names
COMMON_NAMES = {
    # English / Western
    "sarah", "sara", "john", "jane", "david", "michael", "emily", "jessica",
    "daniel", "james", "robert", "william", "alex", "alexander", "chris",
    "christopher", "mary", "anna", "lisa", "mark", "paul", "peter", "steven",
    "brian", "kevin", "jason", "rachel", "amanda", "elizabeth", "laura", "sam",
    "samuel", "tom", "thomas", "ben", "benjamin", "grace", "chloe", "oliver",
    "jack", "emma", "sophia", "lucas", "ethan", "noah", "mason", "logan",
    # Asian / Malaysian / Singaporean / Chinese
    "tan", "lee", "lim", "wong", "ng", "ong", "chin", "chong", "chan",
    "teoh", "low", "yap", "chua", "koh", "sim", "tay", "ho", "goh",
    "chen", "lin", "wang", "zhang", "liu", "yang", "huang", "wu", "zhou",
    "ahmad", "ali", "muhammad", "mohd", "nur", "siti", "fatimah", "aminah",
    "zainal", "hassan", "hussein", "ismail", "ibrahim", "osman", "farid",
    "kumar", "sharma", "singh", "patel", "priya", "suresh", "raj", "ravi",
    "devi", "anand", "deepak", "arun", "meena", "sanjay", "vijay"
}

# Words that should NEVER be classified as names
FALSE_POSITIVE_WORDS = {
    # Booking & scheduling
    "booking", "book", "appointment", "please", "pls", "tomorrow", "today",
    "yesterday", "monday", "tuesday", "wednesday", "thursday", "friday",
    "saturday", "sunday", "morning", "afternoon", "evening", "night", "slots",
    "slot", "time", "date", "service", "consultation", "session", "yes", "no",
    "cancel", "reschedule", "check", "confirm", "available", "hello", "hi", "hey",
    # Pronouns, determiners & articles
    "my", "your", "our", "their", "his", "her", "its", "this", "that", "these",
    "those", "the", "a", "an", "any", "some", "all", "each", "every", "me",
    "you", "us", "them", "him",
    # Common tech/contact nouns
    "phone", "number", "numbers", "num", "no", "email", "address", "account",
    "contact", "details", "info", "record", "records", "name", "names", "profile",
    "user", "customer", "person", "system", "whatsapp",
    # Auxiliary verbs & question words
    "can", "could", "would", "will", "is", "are", "do", "does", "have", "has",
    "had", "what", "which", "who", "where", "when", "why", "how", "under", "for",
    # Words that follow "I am" / "I'm" but are not names
    "interested", "looking", "asking", "wondering", "free", "busy", "here", "fine",
    "ok", "okay", "sorry", "not", "going", "trying", "planning", "coming", "late",
    "new", "back", "done", "ready", "sure", "also", "just", "still", "so", "very",
    # Bahasa Melayu
    "saya", "aku", "nak", "mahu", "hendak", "boleh", "tempah", "tempahan", "slot",
    "esok", "hari", "ini", "itu", "dan", "untuk", "dengan", "ada", "tak", "tidak",
    "pagi", "petang", "malam", "terima", "kasih", "sis", "kak", "akak", "bang",
}


class PIIScrubberService:
    """
    Enterprise PII Redaction & Vault Service:
    1. Detects and extracts personal identifiers (Phone, Email, NRIC, Name, Allergies).
    2. Vaults real values locally in Python / database session.
    3. Masks sensitive tokens before text leaves to Gemini API.
    4. Re-hydrates templates before delivering final text to customer.
    """

    # Phone Regex (MY, SG, International formats)
    PHONE_REGEX = re.compile(
        r"(?:(?:\+?60|0)[1-9][0-9]?[ -]?[0-9]{3,4}[ -]?[0-9]{3,4})"  # Malaysia: +6012-3456789, 011-12345678
        r"|(?:\+?65[ -]?[689][0-9]{3}[ -]?[0-9]{4})"                 # Singapore: +65 9123 4567
        r"|(?:\+?[1-9]\d{1,2}[ -]?(?:\d{2,4}[ -]?){2,3}\d{2,4})",    # Generic E.164
        re.IGNORECASE
    )

    # Dates that the generic phone pattern would otherwise swallow (2026-11-28, 28-11-2026)
    DATE_REGEX = re.compile(r"\d{4}[-/ ]\d{1,2}[-/ ]\d{1,2}|\d{1,2}[-/ ]\d{1,2}[-/ ]\d{4}")

    # Email Regex
    EMAIL_REGEX = re.compile(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b"
    )

    # National ID / IC Regex (MY IC: 000000-00-0000, SG NRIC: S1234567A)
    IC_REGEX = re.compile(
        r"\b\d{6}-\d{2}-\d{4}\b"
        r"|\b[STFGstfg]\d{7}[A-Za-z]\b"
    )

    # Allergy / Medical note patterns
    ALLERGY_PATTERNS = [
        re.compile(r"(?:allergic to|allergy to|allergy:?|allergies:?)\s+([a-zA-Z0-9,\s]+?)(?=[.!?\n]|and\s+(?:can|could|please|i)|$)", re.IGNORECASE),
        re.compile(r"(?:i have|suffering from)\s+([a-zA-Z\s]+(?:allergy|allergies|asthma|eczema|diabetes|hypertension|condition))", re.IGNORECASE),
        # Bahasa Melayu: "alah kepada lateks", "alergi terhadap akrilik", "ada alahan monomer"
        re.compile(r"(?:alah|alergi|alahan)\s+(?:kepada|terhadap|pada|dengan)?\s*([a-zA-Z0-9,\s]+?)(?=[.!?\n]|\s+(?:dan|boleh|tolong|saya)\b|$)", re.IGNORECASE),
    ]

    # Explicit Name Prefix patterns - strictly avoid matching 'under my phone', 'under this number'
    NAME_PREFIX_PATTERNS = [
        # Bahasa Melayu: "nama saya Aisyah binti Ahmad", "saya bernama Aisyah"
        re.compile(r"(?:nama saya|saya bernama|nama aku|nama)\s*[:\-]?\s+([A-Za-z@']+(?:\s+(?:binti|bin|bt|a/l|a/p|[A-Za-z@']+)\b){0,4})", re.IGNORECASE),
        re.compile(r"(?:my name is|i am|i'm|name is|call me)\s+([A-Za-z]+(?:\s+[A-Za-z]+)?)", re.IGNORECASE),
        re.compile(r"(?:under the name of|under the name)\s+([A-Za-z]+(?:\s+[A-Za-z]+)?)", re.IGNORECASE),
        re.compile(r"(?:under)\s+(?!my\b|this\b|the\b|our\b|your\b|phone\b|number\b|email\b|account\b)([A-Za-z]+(?:\s+[A-Za-z]+)?)", re.IGNORECASE),
        re.compile(r"(?:booking for|book for|appointment for|reserve for)\s+(?!my\b|this\b|the\b|our\b|your\b|phone\b|number\b|me\b)([A-Za-z]+(?:\s+[A-Za-z]+)?)", re.IGNORECASE),
        re.compile(r"(?:name\s*[:\-])\s*([A-Za-z]+(?:\s+[A-Za-z]+)?)", re.IGNORECASE),
    ]

    # Chat Signature / Suffix pattern (e.g. "booking please. sarah" or "thanks, sarah tan")
    SIGNATURE_PATTERN = re.compile(r"(?:[.,\-]\s*)([A-Za-z]+(?:\s+[A-Za-z]+)?)\s*$", re.IGNORECASE)

    @classmethod
    def scrub_inbound_message(
        cls,
        text: str,
        existing_vault: Optional[Dict[str, Any]] = None,
        is_expecting_name: bool = False
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Scans inbound customer message, extracts sensitive data into a vault dict,
        and returns the sanitized text ready to be sent to Gemini.
        """
        vault: Dict[str, Any] = dict(existing_vault or {})
        masked_text = text

        # 1. Extract & Mask Email Addresses
        emails = cls.EMAIL_REGEX.findall(masked_text)
        if emails:
            vault["customer_email"] = emails[0].strip()
            masked_text = cls.EMAIL_REGEX.sub("[EMAIL_ADDRESS]", masked_text)

        # 2. Extract & Mask Phone Numbers
        def _is_phone(match_text: str) -> bool:
            digits = re.sub(r"\D", "", match_text)
            return len(digits) >= 9 and not cls.DATE_REGEX.fullmatch(match_text.strip())

        phones = [m for m in cls.PHONE_REGEX.findall(masked_text) if _is_phone(m)]
        if phones:
            clean_phone = phones[0].replace(" ", "").replace("-", "").strip()
            vault["customer_phone"] = clean_phone
            masked_text = cls.PHONE_REGEX.sub(
                lambda m: "[PHONE_NUMBER]" if _is_phone(m.group(0)) else m.group(0),
                masked_text,
            )

        # 3. Extract & Mask National ID / IC
        ic_matches = cls.IC_REGEX.findall(masked_text)
        if ic_matches:
            vault["national_id"] = ic_matches[0].strip()
            masked_text = cls.IC_REGEX.sub("[NATIONAL_ID]", masked_text)

        # 4. Extract & Mask Allergy / Medical Notes
        for pattern in cls.ALLERGY_PATTERNS:
            match = pattern.search(masked_text)
            if match:
                allergy_val = match.group(1).strip()
                vault["allergies"] = allergy_val
                masked_text = pattern.sub("[ALLERGY_NOTE]", masked_text)

        # 5. Extract & Mask Names
        extracted_name: Optional[str] = None

        # Check A: Explicit Name Prefixes (e.g. "my name is sarah", "book for john tan")
        for pattern in cls.NAME_PREFIX_PATTERNS:
            match = pattern.search(masked_text)
            if match:
                tokens = match.group(1).split()
                # Drop trailing words that are not part of the name ("Aisyah nak tempah")
                while tokens and not cls._is_valid_name_candidate(" ".join(tokens)):
                    tokens.pop()
                candidate = " ".join(tokens)
                if candidate and cls._is_valid_name_candidate(candidate):
                    extracted_name = candidate
                    masked_text = pattern.sub(lambda m: m.group(0).replace(candidate, "[CUSTOMER_NAME]"), masked_text)
                    break

        # Check B: Chat Signature / Trailing Name (e.g. "booking please. sarah")
        if not extracted_name:
            sig_match = cls.SIGNATURE_PATTERN.search(masked_text)
            if sig_match:
                candidate = sig_match.group(1).strip()
                if cls._is_known_or_likely_name(candidate):
                    extracted_name = candidate
                    masked_text = cls.SIGNATURE_PATTERN.sub(lambda m: m.group(0).replace(candidate, "[CUSTOMER_NAME]"), masked_text)

        # Check C: Slot Expectation (Bot asked: "What is your name?" and user replied e.g. "sarah")
        if not extracted_name and is_expecting_name:
            stripped = masked_text.strip().strip(".,-")
            if cls._is_valid_name_candidate(stripped):
                extracted_name = stripped
                masked_text = "[CUSTOMER_NAME]"

        if extracted_name:
            vault["customer_name"] = extracted_name.title()

        return masked_text, vault

    @classmethod
    def hydrate_reply(cls, template_text: str, vault: Dict[str, Any]) -> str:
        """
        Replaces privacy placeholders in Gemini's response with real customer
        values right before delivering the message to WhatsApp.
        """
        hydrated = template_text

        customer_name = vault.get("customer_name")
        # Ensure we don't hydrate false positives
        if customer_name and customer_name.lower() not in FALSE_POSITIVE_WORDS and customer_name != "My Phone":
            hydrated = hydrated.replace("[CUSTOMER_NAME]", customer_name)
            hydrated = hydrated.replace("[CUSTOMER NAME]", customer_name)
            hydrated = hydrated.replace("[Name]", customer_name)
            hydrated = hydrated.replace("[NAME]", customer_name)
        else:
            # Clean fallback: remove template placeholder gracefully
            hydrated = hydrated.replace("[CUSTOMER_NAME]!", "there!")
            hydrated = hydrated.replace("[CUSTOMER_NAME],", "there,")
            hydrated = hydrated.replace("[CUSTOMER_NAME]", "")
            hydrated = hydrated.replace("[CUSTOMER NAME]", "")

        customer_phone = vault.get("customer_phone")
        if customer_phone and not cls._is_raw_lid(customer_phone):
            hydrated = hydrated.replace("[PHONE_NUMBER]", customer_phone)
            hydrated = hydrated.replace("[PHONE NUMBER]", customer_phone)
        else:
            hydrated = hydrated.replace("([PHONE_NUMBER])", "")
            hydrated = hydrated.replace("[PHONE_NUMBER]", "")

        email = vault.get("customer_email")
        if email:
            hydrated = hydrated.replace("[EMAIL_ADDRESS]", email)

        allergies = vault.get("allergies")
        if allergies:
            hydrated = hydrated.replace("[ALLERGY_NOTE]", allergies)

        # Clean up any leftover double spaces
        hydrated = re.sub(r" +", " ", hydrated)
        return hydrated.strip()

    @classmethod
    def _is_valid_name_candidate(cls, word: str) -> bool:
        """Validates that a candidate token is plausible as a name."""
        if not word or len(word) < 2 or len(word) > 40:
            return False
        tokens = word.lower().split()
        for t in tokens:
            if t in FALSE_POSITIVE_WORDS:
                return False
            if not t.replace("/", "").replace("@", "").replace("'", "").isalpha():
                return False
        return True

    @classmethod
    def _is_known_or_likely_name(cls, word: str) -> bool:
        """Checks if a trailing word is a known name or matches common name list."""
        if not cls._is_valid_name_candidate(word):
            return False
        tokens = word.lower().split()
        return any(t in COMMON_NAMES for t in tokens)

    @classmethod
    def _is_raw_lid(cls, phone_str: str) -> bool:
        """Detects if a string is a 15+ digit WhatsApp Linked Device ID (LID) instead of a real phone."""
        if not phone_str:
            return True
        clean = phone_str.replace("+", "").replace("-", "").strip()
        # LIDs are 15-16 digit internal WhatsApp identifiers
        if len(clean) >= 15 and not clean.startswith("601") and not clean.startswith("65"):
            return True
        return False
