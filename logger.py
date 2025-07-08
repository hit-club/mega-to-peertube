import os
import logging
from dotenv import load_dotenv

# Load environment variables
load_dotenv(override=True)

level_name = os.getenv("LOG_LEVEL", "INFO").upper()
numeric_level = getattr(logging, level_name, None)
if not isinstance(numeric_level, int):
    raise ValueError(f"Invalid log level: {level_name}")

logging.basicConfig(level=numeric_level,
                    format="%(asctime)s %(levelname)s [%(name)s] %(message)s")

logger = logging.getLogger("peertube-migration")
