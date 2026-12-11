from pathlib import Path

from dotenv import load_dotenv

# Load <repo>/.env before anything reads configuration. Real environment variables take precedence.
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
