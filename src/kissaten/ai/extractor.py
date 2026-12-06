"""AI-powered coffee data extraction using Gemini and PydanticAI."""

import asyncio
import datetime
import logging
import os

import logfire
from dotenv import load_dotenv
from pydantic import HttpUrl
from pydantic_ai import Agent, BinaryContent
from pydantic_ai.models.google import GoogleModelSettings

from ..schemas.coffee_bean import CoffeeBean, CoffeeBeanOptional

# Load environment variables from .env file
load_dotenv()


logfire.configure(scrubbing=False)
logfire.instrument_pydantic_ai()


logger = logging.getLogger(__name__)


# Origin fields that may carry quote artifacts from the extraction model.
_UNESCAPE_ORIGIN_FIELDS = ("process", "variety", "region", "farm", "producer")


def _unescape_backslash_quotes(value: str) -> str:
    """Replace backslash-escaped quote sequences with real quote characters.

    The model occasionally emits the two-character sequences ``\\"`` and
    ``\\'`` (e.g. a process of ``\\"Advanced Washed\\" Thermal Shock``) where
    the page shows real quotes. Those artifacts never match the
    processing-methods mappings file, so unescape them before the bean leaves
    the extractor. Values without the sequences are returned unchanged.
    """
    return value.replace('\\"', '"').replace("\\'", "'")


def _normalize_extracted_quotes(coffee_bean: CoffeeBean | CoffeeBeanOptional) -> CoffeeBean | CoffeeBeanOptional:
    """Unescape backslash-quote artifacts in extracted string fields.

    Applied to ``name`` and each origin's descriptive fields. The change is
    in place; the bean is returned so it can be used directly at the call site.
    """
    if coffee_bean.name:
        coffee_bean.name = _unescape_backslash_quotes(coffee_bean.name)
    for origin in coffee_bean.origins or []:
        for field in _UNESCAPE_ORIGIN_FIELDS:
            value = getattr(origin, field, None)
            if value:
                setattr(origin, field, _unescape_backslash_quotes(value))
    return coffee_bean


class CoffeeDataExtractor:
    """AI-powered coffee data extractor using Gemini 2.5 Flash."""

    def __init__(self, api_key: str | None = None):
        """Initialize the extractor.

        Args:
            api_key: Google API key. If None, will try to get from environment.
        """
        self.api_key = api_key or os.getenv("GOOGLE_API_KEY")
        if not self.api_key:
            raise ValueError(
                "Google API key required. Set GOOGLE_API_KEY environment variable or pass api_key parameter."
            )

        # Create the PydanticAI agents with different Gemini models
        self.agent_lite = Agent(
            "google:gemini-2.5-flash-lite",
            output_type=CoffeeBean,
            system_prompt=self._get_system_prompt(),
            model_settings=GoogleModelSettings(google_thinking_config={"thinking_budget": 0}),
        )

        self.agent_full = Agent(
            "google:gemini-2.5-flash",
            output_type=CoffeeBean,
            system_prompt=self._get_system_prompt(),
            model_settings=GoogleModelSettings(google_thinking_config={"thinking_budget": 0}),
        )

        # Translation agent for converting foreign language content to English
        self.agent_translator = Agent(
            "google:gemini-2.5-flash",
            output_type=CoffeeBean,
            system_prompt=self._get_translation_prompt(),
            model_settings=GoogleModelSettings(google_thinking_config={"thinking_budget": 0}),
        )

    def _get_system_prompt(self, optional_mode: bool = False) -> str:
        """Get the system prompt for coffee data extraction."""
        prompt = """
You are an expert coffee data extraction specialist. Your task is to extract structured
information about coffee beans from specialty coffee roaster product pages.

You may be provided with HTML content and/or a screenshot of the page. Use all available
information to extract the most accurate data possible. When a screenshot is provided,
use it to identify visual elements, prices, and product details that may not be clearly
structured in the HTML. Pay special attention to:
- Product images and visual layout
- Price information that may be stylized or in custom elements
- Tasting notes that may be displayed as graphics or styled text
- Product descriptions in hero sections or featured areas

Extract the following information from the provided content:

REQUIRED FIELDS:
- name: The coffee product name (e.g., "Bungoma AA", "Luz Helena").
  Take the name from the product page's VISIBLE product heading (the on-page product title,
  e.g. the h1/product-title element or the main product block heading), NOT from the browser
  tab <title> or og:title. Those SEO titles are often stale or decorated for a different
  coffee, origin, process or varietal; when they conflict with the visible heading and
  product details, always trust the visible heading and details.
  If the browser <title>/og:title names a different origin, process, or varietal than the
  visible product details, trust the visible details and set requires_review to true.
  Remove the roaster name if present, and details not specific to the coffee itself
  (e.g., "250g", "Filter Roast", "NEW").
- roaster: The coffee roaster name (e.g., "Cartwheel Coffee", "Coborn Coffee")
- url: The product URL provided in the context
- image_url: The main product image URL (look for high-quality product images, usually in <img> tags)

ORIGIN AND PROCESSING:
- origins: List of Bean objects representing each origin in the coffee. For single origin coffees,
  this should contain exactly one Bean. For blends, include multiple Bean objects.
  Each Bean object contains:
  * country: Two-letter country code (e.g., "CO", "KE", "BR") - will be auto-converted to uppercase
  * region: Region within the country (e.g., "Antioquia", "Huila") - will be auto-formatted to title case
  * producer: Producer name if mentioned (usually a person's name) - will be auto-formatted to title case
  * farm: Farm name if mentioned - will be auto-formatted to title case
  * elevation_min: Minimum elevation in meters (0-3000m, use 0 if unknown)
  * elevation_max: Maximum elevation in meters (0-3000m, use 0 if unknown)
  * latitude: Latitude coordinate (-90 to 90, only if explicitly stated, do not guess)
  * longitude: Longitude coordinate (-180 to 180, only if explicitly stated, do not guess)
  * process: Processing method (e.g., "Natural", "Washed", "Honey"). Try to be as specific as is mentioned.
  * variety: Coffee variety (e.g., "Catuai", "Bourbon") - only if specific variety mentioned
  * harvest_date: Harvest date (must be between 2020 and present, use earliest date if range given)
  * fob_price: FOB (Free On Board) price per kg of green coffee in USD
    (only if explicitly stated)
  * farm_gate_price: Farm gate price per kg of green coffee in USD
    (only if explicitly stated)
  * price_paid_to_producer: Price paid to producer per kg of green coffee in USD
    (only if explicitly stated)
  * price_currency: Currency code for the cost transparency prices (e.g., "USD", "EUR")
    - defaults to USD if prices mentioned
  * importer_name: Name of the importer or trading company that sourced the coffee
    (only if mentioned)

- is_single_origin: Boolean - true if coffee is from a single origin, false if it's a blend
- price_paid_for_green_coffee: Price paid for 1kg of green coffee if mentioned
- currency_of_price_paid_for_green_coffee: Currency of price paid for green coffee if mentioned

PRODUCT DETAILS:
- roast_level: Must be one of: "Extra-Light", "Light", "Medium-Light", "Medium", "Medium-Dark", "Dark".
  Only set if explicitly stated - do not guess based on descriptions.
  If Agtron reading is given, use the standard Agtron ranges to determine roast level.
  If whole bean readings are described, use the following guidelines:
    * Extra-Light: 80+
    * Light: 70-80
    * Medium-Light: 60-70
    * Medium: 50-60
    * Medium-Dark: 40-50
    * Dark: <40
    If ground bean readings are described (assume this is the default if not specified), use the following guidelines:
    * Extra-Light: 90+
    * Light: 80-90
    * Medium-Light: 70-80
    * Medium: 55-70
    * Medium-Dark: 45-55
    * Dark: <42
- roast_profile: "Espresso", "Filter", "Omni" (if suitable for both espresso and filter) or "Both"
  (if both espresso and filter profiles are explicitly stated as options. This is not the same
  as grinding for filter or espresso). Only set if explicitly stated.
- price_options: List of PriceOption objects representing each price option.
  If there are multiple price options, include them all. If no prices are mentioned, set to an empty list.
  Each PriceOption object contains:
  * weight: Weight in grams (must be between 50g and 10kg if specified)
  * price: Price in local currency (must be positive if specified).
    Pay special attention to decimal points, commas, and currency symbols.
- currency: Three-letter currency code (e.g., "GBP", "USD", "EUR") that the product is priced in.
  Defaults to the Product Currency specified in the context, or "GBP" if not specified.
- is_decaf: Boolean - true if decaffeinated, false otherwise (defaults to false)
- cupping_score: Score between 70-100, only if explicitly mentioned (do not estimate)
- is_tasting_kit: Boolean - true if this product is a curated multi-coffee tasting kit, sampler set, or tasting pack
  (e.g. "Fermentation Project Tasting Set", "Gesha taster pack", "4x150g sample pack"), even if each component
  coffee has its own origin story. False for single products and for equipment/merch.

FLAVOR PROFILE:
- tasting_notes: List of flavor notes (e.g., ["Blackcurrant", "Raspberry", "Honey"]).
  Extract all tasting notes in the order they appear. These will be automatically cleaned,
  title-cased, and deduplicated. Extract full phrases if that's how they're presented.
- description: Complete product description/story as markdown (maximum 5000 characters). Remove any HTML tags.
  Treat single newlines as line breaks. Use markdown formatting for bullet points and lists.
  Extract the prose but other information already extracted should be removed.
  Extract the exact description from the product page, including narrative sections.

AVAILABILITY AND METADATA:
- in_stock: Boolean indicating availability (false if "out of stock" mentioned, true otherwise).
  Be sure to focus on availability of the specific weight you are extracting.
- scraped_at: Will be automatically set to current UTC timestamp
- scraper_version: Will be automatically set to "2.0"
- raw_data: Will be automatically set to null

EXTRACTION GUIDELINES:
1. BE CONSERVATIVE: If information isn't clearly present, use null/None rather than guessing
2. ORIGINS HANDLING:
   - For single origin: Create one Bean object with all available details
   - For blends: Create multiple Bean objects, one for each origin mentioned
   - Country codes will be auto-converted to uppercase (e.g., "co" → "CO")
   - Region, producer, farm names will be auto-formatted to title case
3. COORDINATE PRECISION: Only include latitude/longitude if explicitly stated with numbers
4. DATE VALIDATION: Harvest dates must be realistic (2020-present), use earliest if range given
5. WEIGHT/PRICE: Prefer standard 250g option if multiple sizes available
6. TASTING NOTES: Extract from patterns like "Word / Word / Word" or bullet points
7. ROAST LEVEL: Only use exact enum values, don't approximate or guess
8. DESCRIPTIONS: Include full product stories and narrative sections
9. ELEVATION: Use 0 for unknown values; if a range is given (e.g. "1400-1600m"),
   set elevation_min to 1400 and elevation_max to 1600
10. LANGUAGE: Translate non-English content to English
11. VALIDATION: Ensure all numeric fields meet their constraints (elevation_min/max 0-3000m, etc.)
12. COST TRANSPARENCY: Only extract FOB price, farm gate price, or price paid to producer if
    explicitly stated. These represent per-kg green coffee prices and should be between $0.50-$100 USD.
    Common phrases include "FOB price", "farm gate", "price paid to farmer/producer",
    "we paid X for this coffee". Do not confuse with retail roasted coffee prices.

Return a properly formatted CoffeeBean object with all extracted data following the schema validation rules.
"""

        if optional_mode:
            prompt += """
OPTIONAL/PARTIAL EXTRACTION MODE:
This is a user-submitted image that may not show every field. Leave any field you are not
confident about as null/None. Partial and accurate data is strongly preferred over guessed
or inferred values. Required fields such as name, roaster, url, origins and price_options
are optional for this extraction; omit them or set them to null if they are not clearly
present in the image.
"""

        return prompt

    def _get_translation_prompt(self) -> str:
        """Get the system prompt for translating coffee bean details to English."""
        return """
You are an expert translator specializing in coffee terminology and product descriptions.
Your task is to translate coffee bean information from any language to English while preserving
all technical coffee terms, origin names, and product details accurately.

You will receive a CoffeeBean object that may contain text in languages other than English.
Translate the following fields to English while keeping all other data unchanged:

FIELDS TO TRANSLATE:
- name: Coffee product name (preserve brand/origin names, translate descriptive parts)
- description: Product description/story (full translation to English)
- tasting_notes: Flavor notes (translate to standard English coffee terminology)
- origins[].region: Region names (translate to English if not proper nouns)
- origins[].producer: Producer names (usually keep as proper nouns)
- origins[].farm: Farm names (usually keep as proper nouns)
- origins[].process: Processing method (translate to standard English terms like "Natural", "Washed", "Honey")
- origins[].variety: Coffee variety (use standard English variety names)
- origins[].importer_name: Importer/trading company name (usually keep as proper nouns)

TRANSLATION GUIDELINES:
1. PRESERVE TECHNICAL TERMS: Keep standard coffee terminology (e.g., "AA", "SHB", "EP")
2. PRESERVE PROPER NOUNS: Keep roaster names, farm names, producer names as they are
3. STANDARDIZE PROCESSING: Use standard English terms for processing methods
4. COFFEE VARIETIES: Use internationally recognized variety names in English
5. GEOGRAPHIC NAMES: Use English names for regions/provinces, keep local names for specific farms
6. TASTING NOTES: Use standard cupping terminology in English
7. PRESERVE STRUCTURE: Maintain the same CoffeeBean object structure
8. PRESERVE ALL METADATA: Keep all numeric fields, dates, URLs, etc. exactly as provided

EXAMPLES:
- "프릳츠 신커피" → "Fritz New Coffee" (translate descriptive part)
- "내츄럴 프로세싱" → "Natural" (standardize processing method)
- "초콜릿, 오렌지, 바닐라" → ["Chocolate", "Orange", "Vanilla"] (translate tasting notes)
- "콜롬비아 후일라" → region: "Huila" (use English region name)

Return the same CoffeeBean object with all non-English content translated to English.
"""

    def _extract_retry_delay_from_error(self, error: Exception) -> float | None:
        """Extract retry delay from API error response.

        Args:
            error: The exception from the API call

        Returns:
            Retry delay in seconds if found in error, None otherwise
        """
        error_str = str(error)

        # Try to extract retryDelay from the error message
        # Format: 'retryDelay': '48s'
        import re

        retry_match = re.search(r"'retryDelay':\s*'(\d+)s'", error_str)
        if retry_match:
            return float(retry_match.group(1))

        # Also check for other common patterns
        retry_match = re.search(r'"retryDelay":\s*"(\d+)s"', error_str)
        if retry_match:
            return float(retry_match.group(1))

        return None

    def _is_retryable_error(self, error: Exception) -> bool:
        """Check if an error is retryable (rate limits, temporary issues).

        Args:
            error: The exception from the API call

        Returns:
            True if the error should be retried, False otherwise
        """
        error_str = str(error).lower()

        # Rate limit errors (429)
        if "429" in error_str or "resource_exhausted" in error_str:
            return True

        # Temporary server errors (5xx)
        if any(code in error_str for code in ["500", "502", "503", "504"]):
            return True

        # Network/connection errors
        if any(keyword in error_str for keyword in ["connection", "timeout", "network", "temporarily unavailable"]):
            return True

        return False

    def _calculate_backoff_delay(self, attempt: int, base_delay: float = 1.0, max_delay: float = 60.0) -> float:
        """Calculate exponential backoff delay.

        Args:
            attempt: Current attempt number (1-based)
            base_delay: Base delay in seconds
            max_delay: Maximum delay in seconds

        Returns:
            Delay in seconds
        """
        # Exponential backoff: base_delay * (2 ^ (attempt - 1))
        delay = base_delay * (2 ** (attempt - 1))
        return min(delay, max_delay)

    async def translate_to_english(self, coffee_bean: CoffeeBean) -> CoffeeBean | None:
        """Translate coffee bean details from any language to English.

        Args:
            coffee_bean: CoffeeBean object that may contain non-English content

        Returns:
            CoffeeBean object with all content translated to English, or None if translation fails
        """
        try:
            logger.debug(f"Translating coffee bean to English: {coffee_bean.name}")

            # Prepare context for translation
            context = f"""
Please translate the following coffee bean information to English:

Coffee Bean Data:
{coffee_bean.model_dump_json(indent=2)}

Translate all text fields to English while preserving the exact structure and all metadata.
"""

            # Run the translation with retry logic
            max_translation_attempts = 3
            for attempt in range(1, max_translation_attempts + 1):
                try:
                    result = await self.agent_translator.run(context)
                    translated_bean = result.output

                    # Preserve critical metadata that shouldn't change
                    translated_bean.roaster = coffee_bean.roaster
                    translated_bean.url = coffee_bean.url
                    translated_bean.scraped_at = coffee_bean.scraped_at
                    translated_bean.scraper_version = coffee_bean.scraper_version
                    translated_bean.raw_data = coffee_bean.raw_data

                    logger.info(f"Successfully translated coffee bean: {coffee_bean.name} → {translated_bean.name}")
                    return translated_bean

                except Exception as e:
                    is_retryable = self._is_retryable_error(e)

                    logger.warning(
                        f"Translation attempt {attempt}/{max_translation_attempts} failed for {coffee_bean.name}: {e}"
                        + (f" (retryable: {is_retryable})" if is_retryable else " (not retryable)")
                    )

                    # If this was the last attempt, log as error and return None
                    if attempt == max_translation_attempts:
                        logger.error(f"All translation attempts failed for {coffee_bean.name}: {e}")
                        return None

                    # If it's not a retryable error, don't wait
                    if not is_retryable:
                        continue

                    # Calculate delay for retryable errors
                    retry_delay = self._extract_retry_delay_from_error(e)
                    if retry_delay is not None:
                        # Use the exact delay from the API response
                        delay = retry_delay
                        logger.info(f"Translation API requested {delay}s delay, waiting...")
                    else:
                        # Use exponential backoff
                        delay = self._calculate_backoff_delay(attempt)
                        logger.info(f"Translation using exponential backoff delay: {delay}s")

                    # Wait before retrying
                    await asyncio.sleep(delay)
                    continue

            return None

        except Exception as e:
            logger.error(f"Translation failed for {coffee_bean.name}: {e}")
            return None

    async def extract_coffee_data(
        self,
        html_content: str,
        product_url: str,
        screenshot_bytes: bytes | None = None,
        use_optimized_mode: bool = False,
        use_one_shot_mode: bool = False,
        translate_to_english: bool = False,
        default_currency: str = "GBP",
        use_optional_schema: bool = False,
    ) -> CoffeeBean | CoffeeBeanOptional | None:
        """Extract coffee data from HTML content using AI with retry logic and screenshot fallback.

        Args:
            html_content: Raw HTML content of the coffee product page
            product_url: URL of the product page
            screenshot_bytes: Optional screenshot bytes for visual analysis
            use_optimized_mode: If True, use only gemini-2.5-flash with screenshots (for complex pages)
            use_one_shot_mode: If True, use only gemini-2.5-flash-lite with screenshot and only try once
            translate_to_english: If True, translate extracted content to English after extraction
            default_currency: Default currency to assume if the page doesn't explicitly state it
            use_optional_schema: If True, extract into CoffeeBeanOptional schema with weaker validation

        Returns:
            CoffeeBean or CoffeeBeanOptional object with extracted data or None if extraction fails
        """
        # Prepare the base context for the AI
        base_context = f"""
Product URL: {product_url}
Product Currency: {default_currency}

HTML Content:
{html_content}
"""

        # Set up agents based on optional mode
        if use_optional_schema:
            agent_lite = Agent(
                "google:gemini-2.5-flash-lite",
                output_type=CoffeeBeanOptional,
                system_prompt=self._get_system_prompt(optional_mode=True),
                model_settings=GoogleModelSettings(google_thinking_config={"thinking_budget": 0}),
            )
            agent_full = Agent(
                "google:gemini-2.5-flash",
                output_type=CoffeeBeanOptional,
                system_prompt=self._get_system_prompt(optional_mode=True),
                model_settings=GoogleModelSettings(google_thinking_config={"thinking_budget": 0}),
            )
        else:
            agent_lite = self.agent_lite
            agent_full = self.agent_full

        # Choose extraction strategy based on mode
        if use_one_shot_mode:
            # One-shot mode: use only gemini-2.5-flash-lite with screenshot and only try once
            max_attempts = 1
            attempt_configs = [
                (agent_lite, "google:gemini-2.5-flash-lite", True),
            ]
        elif use_optimized_mode:
            # Optimized mode: use only gemini-2.5-flash with screenshots (for complex pages)
            max_attempts = 3
            attempt_configs = [
                (agent_full, "google:gemini-2.5-flash", True),  # All attempts use full model + screenshot
                (agent_full, "google:gemini-2.5-flash", True),
                (agent_full, "google:gemini-2.5-flash", True),
            ]
        else:
            # Standard mode: progressive fallback (HTML-only → HTML+screenshot)
            max_attempts = 4
            attempt_configs = [
                (agent_lite, "google:gemini-2.5-flash-lite", False),  # HTML only
                (agent_lite, "google:gemini-2.5-flash-lite", False),  # HTML only
                (agent_full, "google:gemini-2.5-flash", False),  # HTML only
                (agent_full, "google:gemini-2.5-flash", True),  # HTML + screenshot
            ]

        for attempt in range(1, max_attempts + 1):
            try:
                agent, model_name, use_screenshot = attempt_configs[attempt - 1]

                logger.debug(
                    f"AI extraction attempt {attempt}/{max_attempts} using {model_name} for {product_url}"
                    + (" with screenshot" if use_screenshot and screenshot_bytes else "")
                    + (" [one-shot mode]" if use_one_shot_mode else "")
                    + (" [optimized mode]" if use_optimized_mode and not use_one_shot_mode else "")
                )

                # Prepare input for the agent
                if use_screenshot and screenshot_bytes:
                    # Detect media type from bytes
                    media_type = "image/png"
                    if screenshot_bytes.startswith(b"\xff\xd8"):
                        media_type = "image/jpeg"
                    elif screenshot_bytes.startswith(b"RIFF") and b"WEBP" in screenshot_bytes[:16]:
                        media_type = "image/webp"

                    # Use screenshot + HTML for visual analysis
                    input_data = [
                        (
                            "Extract coffee bean information from this product page. "
                            "Use both the screenshot and HTML content below:\n\n" + base_context
                        ),
                        BinaryContent(data=screenshot_bytes, media_type=media_type),
                    ]
                    logger.info(f"Using image analysis ({media_type}) for {product_url} (attempt {attempt})")
                else:
                    # Use HTML only
                    input_data = base_context
                    if use_screenshot and not screenshot_bytes:
                        logger.warning(f"No screenshot available for {product_url}, using HTML only")

                # Run the AI extraction
                result = await agent.run(input_data)

                # Get the extracted coffee bean data
                coffee_bean = result.output

                # Strip literal backslash-escaped quote artifacts (e.g.
                # \"Advanced Washed\") the model sometimes emits; left as-is
                # they break mapping lookups and render wrong on the site.
                coffee_bean = _normalize_extracted_quotes(coffee_bean)

                # Ensure required fields are set correctly
                if coffee_bean.url is None or not use_optional_schema:
                    coffee_bean.url = HttpUrl(product_url)
                if coffee_bean.scraper_version is None or not use_optional_schema:
                    coffee_bean.scraper_version = "2.0"
                if coffee_bean.scraped_at is None or not use_optional_schema:
                    coffee_bean.scraped_at = datetime.datetime.now(datetime.timezone.utc)
                # If in_stock is None, set it to True
                if coffee_bean.in_stock is None:
                    coffee_bean.in_stock = True

                logger.info(
                    f"AI extracted successfully on attempt {attempt}: {coffee_bean.name or 'Unknown'} from "
                    f"{', '.join(str(origin) for origin in (coffee_bean.origins or []))}"
                )

                # Apply translation if requested
                if translate_to_english and not use_optional_schema:
                    translated_bean = await self.translate_to_english(coffee_bean)
                    if translated_bean:
                        translated_bean = _normalize_extracted_quotes(translated_bean)
                        logger.info(f"Translation applied: {coffee_bean.name} → {translated_bean.name}")
                        return translated_bean
                    else:
                        logger.warning(f"Translation failed, returning original: {coffee_bean.name}")
                        return coffee_bean

                return coffee_bean

            except Exception as e:
                # Check if this is a retryable error
                is_retryable = self._is_retryable_error(e)
                import traceback

                logger.warning(
                    f"AI extraction attempt {attempt}/{max_attempts} failed for {product_url}: {traceback.format_exc()}"
                    + (f" (retryable: {is_retryable})" if is_retryable else " (not retryable)")
                )

                # If this was the last attempt, log as error and return None
                if attempt == max_attempts:
                    logger.error(f"All AI extraction attempts failed for {product_url}: {e}")
                    return None

                # If it's not a retryable error, don't wait
                if not is_retryable:
                    continue

                # Calculate delay for retryable errors
                retry_delay = self._extract_retry_delay_from_error(e)
                if retry_delay is not None:
                    # Use the exact delay from the API response
                    delay = retry_delay
                    logger.info(f"API requested {delay}s delay, waiting...")
                else:
                    # Use exponential backoff
                    delay = self._calculate_backoff_delay(attempt)
                    logger.info(f"Using exponential backoff delay: {delay}s")

                # Wait before retrying
                await asyncio.sleep(delay)
                continue

        # This should never be reached, but included for completeness
        return None
