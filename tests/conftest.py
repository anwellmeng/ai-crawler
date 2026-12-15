import os

# Set before analyze.py calls load_dotenv, which never overrides existing
# variables: no test can spend money with the real key from .env.
os.environ["ANTHROPIC_API_KEY"] = "test-key"
os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9"
