import os

# Set before analyze.py calls load_dotenv, which never overrides existing
# variables: no test can reach OpenRouter with the real key from .env.
os.environ["OPENROUTER_API_KEY"] = "test-key"
os.environ["OPENROUTER_BASE_URL"] = "http://127.0.0.1:9"
